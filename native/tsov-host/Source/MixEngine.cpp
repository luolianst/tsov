#include "MixEngine.h"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <functional>
#include <iostream>
#include <limits>
#include <thread>
#include <unordered_set>
#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

namespace
{
// Control thread only. One mask per physical core, including allowed SMT siblings.
std::vector<uint64_t> findPerformanceCores()
{
    std::vector<uint64_t> cores;
#if defined(_WIN64)
    DWORD_PTR allowed = 0, system = 0;
    DWORD bytes = 0;
    if (GetActiveProcessorGroupCount() != 1
        || ! GetProcessAffinityMask(GetCurrentProcess(), &allowed, &system))
        return {};
    GetLogicalProcessorInformationEx(RelationProcessorCore, nullptr, &bytes);
    if (! bytes) return {};
    std::vector<uint8_t> data(bytes);
    auto* first = reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(data.data());
    if (! GetLogicalProcessorInformationEx(RelationProcessorCore, first, &bytes)) return {};
    int highest = -1, lowest = 256;
    for (DWORD offset = 0; offset < bytes;)
    {
        auto* item = reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(data.data() + offset);
        if (! item->Size || item->Size > bytes - offset) return {};
        offset += item->Size;
        const auto& p = item->Processor;
        if (p.GroupCount != 1 || p.GroupMask[0].Group != 0) return {};
        const int level = p.EfficiencyClass;
        lowest = std::min(lowest, level);
        if (level > highest)
        {
            highest = level;
            cores.clear();
        }
        const auto mask = p.GroupMask[0].Mask & allowed;
        if (mask && level == highest && cores.size() < 16) cores.push_back(mask);
    }
    if (lowest == highest || cores.size() < 2) return {};
#endif
    return cores;
}

// Audio device and bounce threads belong to the caller. Restore on every exit.
struct ScopedRenderCore
{
#if defined(_WIN64)
    DWORD_PTR previous = 0;
    explicit ScopedRenderCore(uint64_t mask)
    {
        if (mask) previous = SetThreadAffinityMask(GetCurrentThread(), mask);
    }
    ~ScopedRenderCore()
    {
        if (previous) SetThreadAffinityMask(GetCurrentThread(), previous);
    }
#else
    explicit ScopedRenderCore(uint64_t) {}
#endif
};

double chooseSampleRate(const juce::Array<double>& rates, double requested)
{
    if (rates.isEmpty() || rates.contains(requested))
        return requested;
    return *std::min_element(rates.begin(), rates.end(), [requested](double a, double b)
    {
        return std::abs(a - requested) < std::abs(b - requested);
    });
}

int chooseBufferSize(const juce::Array<int>& sizes, int requested)
{
    if (sizes.isEmpty() || sizes.contains(requested))
        return requested;
    auto it = std::find_if(sizes.begin(), sizes.end(), [requested](int size) { return size >= requested; });
    return it != sizes.end() ? *it : sizes.getLast();
}

void addEvent(std::vector<tsov::MixTimedEvent>& events, int64_t sample, juce::MidiMessage message)
{
    events.push_back({ sample, std::move(message) });
}

// Worst-case panic = 2048 note-offs + 16 pedal resets + CC123, reserved
// before renderBlock so the audio thread never has to grow MidiBuffer.
constexpr size_t kMidiPanicReserveBytes = 32 * 1024;

size_t midiCapacityFor(size_t eventCount)
{
    return juce::jmax<size_t>(kMidiPanicReserveBytes, eventCount * 64 + 256);
}

size_t eventCursorForSample(const std::vector<tsov::MixTimedEvent>& events, int64_t sample)
{
    return (size_t) std::distance(
        events.begin(),
        std::lower_bound(events.begin(), events.end(), sample,
                         [](const tsov::MixTimedEvent& event, int64_t value)
                         {
                             return event.sample < value;
                         }));
}

thread_local int audioRenderDepth = 0;
} // namespace

namespace tsov
{
class MixEngine::AudioCallbackGuard
{
public:
    explicit AudioCallbackGuard(MixEngine& ownerToUse)
        : owner(ownerToUse)
    {
        owner.audioCallbacksInFlight.fetch_add(1, std::memory_order_acq_rel);
        ++audioRenderDepth;
    }

    ~AudioCallbackGuard()
    {
        --audioRenderDepth;
        owner.audioCallbacksInFlight.fetch_sub(1, std::memory_order_acq_rel);
        owner.audioCallbackEpoch.fetch_add(1, std::memory_order_acq_rel);
    }

private:
    MixEngine& owner;
};

class MixEngine::SourceInFlightGuard
{
public:
    explicit SourceInFlightGuard(Track& trackToGuard)
        : track(trackToGuard)
    {
        if (track.sourceExclusive.load(std::memory_order_acquire))
            return;

        track.sourceInFlight.fetch_add(1, std::memory_order_acq_rel);
        if (track.sourceExclusive.load(std::memory_order_acquire))
        {
            track.sourceInFlight.fetch_sub(1, std::memory_order_acq_rel);
            return;
        }
        entered = true;
    }

    ~SourceInFlightGuard()
    {
        if (entered)
            track.sourceInFlight.fetch_sub(1, std::memory_order_acq_rel);
    }

    bool isSafe() const noexcept { return entered; }

private:
    Track& track;
    bool entered = false;
};

class MixEngine::SlotInFlightGuard
{
public:
    explicit SlotInFlightGuard(EffectSlot& slotToGuard)
        : slot(slotToGuard)
    {
        if (slot.exclusive.load(std::memory_order_acquire))
            return;

        slot.inFlight.fetch_add(1, std::memory_order_acq_rel);
        if (slot.exclusive.load(std::memory_order_acquire))
        {
            slot.inFlight.fetch_sub(1, std::memory_order_acq_rel);
            return;
        }
        entered = true;
    }

    ~SlotInFlightGuard()
    {
        if (entered)
            slot.inFlight.fetch_sub(1, std::memory_order_acq_rel);
    }

    bool isSafe() const noexcept { return entered; }

private:
    EffectSlot& slot;
    bool entered = false;
};

MixEngine::PluginPinGuard::PluginPinGuard(
    std::shared_ptr<void> ownerToKeep,
    juce::AudioPluginInstance* pluginToPin,
    std::atomic<bool>* exclusiveToOwn,
    std::atomic<int>* inFlightToWait,
    std::atomic<int>* externalPinsToHold,
    EffectSlot* effectToPin,
    Track* trackToPin,
    bool ownsExclusiveToHold) noexcept
    : owner(std::move(ownerToKeep)),
      plugin(pluginToPin),
      exclusiveFlag(exclusiveToOwn),
      inFlightCounter(inFlightToWait),
      externalPinCounter(externalPinsToHold),
      effect(effectToPin),
      track(trackToPin),
      ownsExclusive(ownsExclusiveToHold)
{
}

MixEngine::PluginPinGuard::~PluginPinGuard()
{
    if (exclusiveFlag != nullptr && ownsExclusive)
        exclusiveFlag->store(false, std::memory_order_release);
    if (externalPinCounter != nullptr)
        externalPinCounter->fetch_sub(1, std::memory_order_acq_rel);
}

MixEngine::MixEngine()
{
    const auto policy = juce::SystemStats::getEnvironmentVariable("TSOV_RENDER_POLICY", "");
    if (policy != "legacy")
        performanceCores = findPerformanceCores();
    if (policy != "physical")
        for (auto mask : performanceCores)
            if ((mask & (mask - 1)) != 0)
                helperCores.push_back(mask);
    measureSchedule = juce::SystemStats::getEnvironmentVariable("TSOV_RENDER_STATS", "") == "1";
    activeSnapshot = std::make_shared<const GraphSnapshot>();
    startRenderWorkerPool();
}

MixEngine::~MixEngine()
{
    close();
    drainRetireQueue();
}

void MixEngine::startRenderWorkerPool()
{
    if (renderWorkersStarted.exchange(true, std::memory_order_acq_rel))
        return;

    stopRenderWorkers.store(false, std::memory_order_release);
    const auto hardwareThreads = (int) std::thread::hardware_concurrency();
    const auto workerCount = performanceCores.empty()
        ? juce::jlimit(0, 4, hardwareThreads - 1)
        : (int) (performanceCores.size() + helperCores.size()) - 1;
    renderWorkers.reserve((size_t) workerCount);
    try
    {
        for (int i = 0; i < workerCount; ++i)
            renderWorkers.emplace_back([this, i]
            {
                const auto index = (size_t) i + 1;
                const bool helper = ! performanceCores.empty() && index >= performanceCores.size();
                const auto mask = helper ? helperCores[index - performanceCores.size()]
                                : performanceCores.empty() ? 0 : performanceCores[index];
                ScopedRenderCore core(mask);
                renderWorkerLoop(helper);
            });
    }
    catch (...)
    {
        {
            std::lock_guard<std::mutex> lock(renderWorkerMutex);
            stopRenderWorkers.store(true, std::memory_order_release);
        }
        renderWorkerCv.notify_all();
        helperCv.notify_all();
        for (auto& worker : renderWorkers)
            if (worker.joinable())
                worker.join();
        renderWorkers.clear();
        stopRenderWorkers.store(false, std::memory_order_release);
        renderWorkersStarted.store(false, std::memory_order_release);
        throw;
    }
}

void MixEngine::stopRenderWorkerPool()
{
    if (! renderWorkersStarted.exchange(false, std::memory_order_acq_rel))
        return;

    {
        std::lock_guard<std::mutex> lock(renderWorkerMutex);
        stopRenderWorkers.store(true, std::memory_order_release);
    }
    renderWorkerCv.notify_all();
    helperCv.notify_all();
    for (auto& worker : renderWorkers)
        if (worker.joinable())
            worker.join();
    renderWorkers.clear();
    stopRenderWorkers.store(false, std::memory_order_release);
}

void MixEngine::renderWorkerLoop(bool helper)
{
#if defined(_WIN64)
    bool elevated = false;
#endif
    auto& ready = helper ? helperCv : renderWorkerCv;
    auto& published = helper ? helperGeneration : jobGeneration;
    auto observedGeneration = published.load(std::memory_order_acquire);
    for (;;)
    {
        {
            std::unique_lock<std::mutex> lock(renderWorkerMutex);
            ready.wait(lock, [this, &published, observedGeneration]
            {
                return stopRenderWorkers.load(std::memory_order_acquire)
                    || published.load(std::memory_order_acquire) != observedGeneration;
            });
            if (stopRenderWorkers.load(std::memory_order_acquire))
                return;
            observedGeneration = published.load(std::memory_order_acquire);
        }

#if defined(_WIN64)
        // Only dedicated workers. Never change the device or UI thread's priority.
        // A late worker may see a newer generation, so use independent atomic state.
        const bool realtime = workerRealtime.load(std::memory_order_relaxed);
        if (! performanceCores.empty() && realtime != elevated
            && SetThreadPriority(GetCurrentThread(),
                                 realtime ? THREAD_PRIORITY_HIGHEST : THREAD_PRIORITY_NORMAL))
            elevated = realtime;
#endif
        juce::ScopedNoDenormals noDenormals;
        consumeRenderJob(observedGeneration, helper);
    }
}

void MixEngine::consumeRenderJob(uint64_t generation, bool helper)
{
    for (;;)
    {
        auto cursor = jobNextTrackIndex.load(std::memory_order_acquire);
        auto claimed = false;
        int trackIndex = -1;
        while ((uint32_t) (cursor >> 32) == (uint32_t) generation)
        {
            const auto end = (int) ((cursor >> 16) & 0xffffu);
            const auto front = (int) (cursor & 0xffffu);
            if (front >= end || (helper && end <= (int) performanceCores.size()))
                break;
            // Performance cores own the heavy prefix. Helpers steal cheap work
            // from the tail without ever competing for the same index.
            trackIndex = helper ? end - 1 : front;
            const auto nextCursor = helper ? cursor - (1ull << 16) : cursor + 1;
            if (jobNextTrackIndex.compare_exchange_weak(
                    cursor,
                    nextCursor,
                    std::memory_order_acq_rel,
                    std::memory_order_acquire))
            {
                claimed = true;
                break;
            }
        }
        if (! claimed)
            break;
        if (activeJob.ordered)
            trackIndex = activeJob.order[(size_t) trackIndex];

        auto* track = activeJob.snapshot != nullptr
                    && trackIndex >= 0
                    && trackIndex < (int) activeJob.snapshot->tracks.size()
            ? activeJob.snapshot->tracks[(size_t) trackIndex].get()
            : nullptr;
        if (track != nullptr)
        {
            try
            {
                processTrackStage(*track,
                                  trackIndex,
                                  activeJob.start,
                                  activeJob.numSamples,
                                  activeJob.isPlaying);
            }
            catch (...)
            {
                track->stageActive = false;
                if (track->buffer.getNumChannels() > 0)
                    track->buffer.clear();
                track->peak.store(0.0f, std::memory_order_relaxed);
                static std::atomic<int> workerErrLogs { 0 };
                if (workerErrLogs.fetch_add(1, std::memory_order_relaxed) < 16)
                    std::cerr << "[tsov-host] processTrackStage exception (worker) track="
                              << trackIndex << " name=" << track->name << std::endl;
            }
        }

        jobRemaining.fetch_sub(1, std::memory_order_acq_rel);
    }
}

juce::String MixEngine::makeUid(const juce::String& prefix)
{
    const auto id = nextObjectId.fetch_add(1, std::memory_order_relaxed);
    return prefix + "-" + juce::String((juce::int64) id);
}

double MixEngine::preparationSampleRate() const
{
    const auto current = actualSampleRate.load(std::memory_order_acquire);
    return current > 0.0 ? current : cfg.sampleRate;
}

int MixEngine::preparationBlockSize() const
{
    const auto current = actualBlockSize.load(std::memory_order_acquire);
    return current > 0 ? current : cfg.blockSize;
}

void MixEngine::ensureTrackBuffers(Track& track, double rate, int blockSize)
{
    juce::ignoreUnused(rate);
    const auto outputChannels = track.plugin != nullptr
                              ? juce::jmax(2, track.plugin->getTotalNumOutputChannels())
                              : 2;
    track.buffer.setSize(outputChannels, juce::jmax(1, blockSize));
    track.effectsScratch.setSize(2, juce::jmax(1, blockSize));
    track.buffer.clear();
    track.effectsScratch.clear();
    track.midi.ensureSize(midiCapacityFor(track.events.size()));
}

void MixEngine::resolveTrackRouting(
    Track& track,
    const std::vector<std::shared_ptr<Bus>>& busList)
{
    track.targetBusIndex = -1;
    if (track.busName.isNotEmpty() && track.busName != "master")
    {
        for (int i = 0; i < (int) busList.size(); ++i)
        {
            if (busList[(size_t) i] != nullptr && busList[(size_t) i]->name == track.busName)
            {
                track.targetBusIndex = i;
                break;
            }
        }
    }

    for (auto& send : track.sends)
    {
        send.busIndex = -1;
        if (send.busName.isEmpty() || send.busName == "master")
            continue;
        for (int i = 0; i < (int) busList.size(); ++i)
        {
            if (busList[(size_t) i] != nullptr && busList[(size_t) i]->name == send.busName)
            {
                send.busIndex = i;
                break;
            }
        }
    }
}

void MixEngine::resolveAllRoutingLocked()
{
    for (auto& track : controlTracks)
    {
        if (track == nullptr)
            continue;
        const juce::SpinLock::ScopedLockType lock(track->mixLock);
        resolveTrackRouting(*track, controlBuses);
    }
}

std::shared_ptr<const MixEngine::GraphSnapshot> MixEngine::buildControlSnapshotLocked() const
{
    auto snapshot = std::make_shared<GraphSnapshot>();
    snapshot->tracks = controlTracks;
    snapshot->buses = controlBuses;
    snapshot->masterEffects = controlMasterEffects;
    snapshot->revision = publishedRevision.load(std::memory_order_acquire) + 1;
    return snapshot;
}

void MixEngine::publishSnapshot(std::shared_ptr<const GraphSnapshot> snapshot)
{
    if (snapshot == nullptr)
        return;
    const auto revision = snapshot->revision;
    {
        const juce::SpinLock::ScopedLockType lock(snapshotLock);
        activeSnapshot.swap(snapshot);
    }
    publishedRevision.store(revision, std::memory_order_release);
}

void MixEngine::publishControlGraphLocked()
{
    publishSnapshot(buildControlSnapshotLocked());
}

std::shared_ptr<const MixEngine::GraphSnapshot> MixEngine::currentSnapshot() const
{
    const juce::SpinLock::ScopedLockType lock(snapshotLock);
    return activeSnapshot;
}

bool MixEngine::cloneCurrentGraph(StagingGraph& staged) const
{
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    staged.tracks = controlTracks;
    staged.buses = controlBuses;
    staged.masterEffects = controlMasterEffects;
    staged.baseRevision = publishedRevision.load(std::memory_order_acquire);
    return true;
}

void MixEngine::enqueueRetiredLocked(RetiredGraphObjects&& retired)
{
    for (auto& track : retired.tracks)
        if (track != nullptr)
            retireQueueTracks.push_back(std::move(track));
    for (auto& effect : retired.effects)
        if (effect != nullptr)
            retireQueueEffects.push_back(std::move(effect));
    for (auto& bus : retired.buses)
        if (bus != nullptr)
            retireQueueBuses.push_back(std::move(bus));

    retiredCount.store(retireQueueTracks.size()
                         + retireQueueEffects.size()
                         + retireQueueBuses.size(),
                       std::memory_order_release);
}

void MixEngine::enqueueRetired(
    const std::vector<std::shared_ptr<Track>>& retiredTracks,
    const std::vector<std::shared_ptr<EffectSlot>>& retiredEffects,
    const std::vector<std::shared_ptr<Bus>>& retiredBuses)
{
    RetiredGraphObjects retired;
    retired.tracks = retiredTracks;
    retired.effects = retiredEffects;
    retired.buses = retiredBuses;
    const juce::CriticalSection::ScopedLockType lock(retireLock);
    enqueueRetiredLocked(std::move(retired));
}

bool MixEngine::isAudioThread() const
{
    return audioRenderDepth > 0;
}

bool MixEngine::waitForAudioFence()
{
    if (! deviceRunning())
        return true;
    if (isAudioThread())
        return false;

    if (audioCallbacksInFlight.load(std::memory_order_acquire) == 0)
        return true;

    const auto epochAtEntry = audioCallbackEpoch.load(std::memory_order_acquire);
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(200);
    while (std::chrono::steady_clock::now() < deadline)
    {
        if (audioCallbacksInFlight.load(std::memory_order_acquire) == 0
            || audioCallbackEpoch.load(std::memory_order_acquire) != epochAtEntry)
            return true;
        std::this_thread::yield();
    }
    return false;
}

std::shared_ptr<MixEngine::PluginPinGuard> MixEngine::pinPlugin(
    const juce::String& target,
    int trackIndex,
    int fxIndex,
    juce::String& error,
    bool exclusive,
    int timeoutMs)
{
    std::shared_ptr<void> owner;
    juce::AudioPluginInstance* plugin = nullptr;
    std::atomic<bool>* exclusiveFlag = nullptr;
    std::atomic<int>* inFlight = nullptr;
    std::atomic<int>* externalPins = nullptr;
    EffectSlot* effect = nullptr;
    Track* track = nullptr;

    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (target == "track")
        {
            if (trackIndex < 0 || trackIndex >= (int) controlTracks.size())
            {
                error = "track index out of range";
                return {};
            }
            auto& selected = controlTracks[(size_t) trackIndex];
            if (selected == nullptr || selected->plugin == nullptr)
            {
                error = "track has no VST3 source";
                return {};
            }
            owner = selected;
            plugin = selected->plugin.get();
            exclusiveFlag = &selected->sourceExclusive;
            inFlight = &selected->sourceInFlight;
            externalPins = &selected->externalPins;
            track = selected.get();
        }
        else
        {
            auto slot = findControlEffectLocked(target, trackIndex, fxIndex);
            if (slot == nullptr)
            {
                error = "effect slot not found";
                return {};
            }
            owner = slot;
            plugin = slot->plugin.get();
            exclusiveFlag = &slot->exclusive;
            inFlight = &slot->inFlight;
            externalPins = &slot->externalPins;
            effect = slot.get();
        }
        externalPins->fetch_add(1, std::memory_order_acq_rel);
    }

    auto guard = std::shared_ptr<PluginPinGuard>(
        new PluginPinGuard(std::move(owner),
                           plugin,
                           exclusiveFlag,
                           inFlight,
                           externalPins,
                           effect,
                           track,
                           exclusive));

    if (exclusive)
    {
        exclusiveFlag->store(true, std::memory_order_release);
        const auto deadline = std::chrono::steady_clock::now()
                            + std::chrono::milliseconds(juce::jmax(0, timeoutMs));
        while (inFlight->load(std::memory_order_acquire) != 0)
        {
            if (std::chrono::steady_clock::now() >= deadline)
            {
                error = "timed out waiting for plugin in-flight audio callbacks";
                guard.reset();
                return {};
            }
            std::this_thread::yield();
        }
    }

    return guard;
}

MixEngine::GraphTransaction::GraphTransaction(MixEngine& engineToUse)
    : engine(engineToUse)
{
    engine.cloneCurrentGraph(staging);
}

bool MixEngine::GraphTransaction::cloneCurrentGraph(juce::String& error)
{
    if (! engine.cloneCurrentGraph(staging))
    {
        error = "could not clone current graph";
        return false;
    }
    return true;
}

bool MixEngine::GraphTransaction::replaceTrackSource(
    int trackIndex,
    StagedTrackSource&& source,
    juce::String& error)
{
    if (trackIndex < 0 || trackIndex >= (int) staging.tracks.size())
    {
        error = "track index out of range";
        return false;
    }
    if (! engine.prepareTrackSource(source, error))
        return false;
    auto replacement = engine.cloneTrackForSourceReplacement(
        staging.tracks[(size_t) trackIndex], std::move(source));
    if (replacement == nullptr)
    {
        error = "could not stage replacement track source";
        return false;
    }
    staging.tracks[(size_t) trackIndex] = std::move(replacement);
    return true;
}

bool MixEngine::GraphTransaction::replaceTrackSource(
    const juce::String& trackUid,
    StagedTrackSource&& source,
    juce::String& error)
{
    for (int i = 0; i < (int) staging.tracks.size(); ++i)
    {
        if (staging.tracks[(size_t) i] != nullptr
            && staging.tracks[(size_t) i]->uid == trackUid)
            return replaceTrackSource(i, std::move(source), error);
    }
    error = "track uid not found: " + trackUid;
    return false;
}

bool MixEngine::GraphTransaction::insertTrack(
    int atIndex,
    StagedTrackSource&& source,
    int& outIndex,
    juce::String& error)
{
    if (! engine.prepareTrackSource(source, error))
        return false;
    auto track = engine.makeTrackFromStaged(std::move(source), {});
    if (track == nullptr)
    {
        error = "could not stage inserted track";
        return false;
    }
    const auto index = juce::jlimit(0, (int) staging.tracks.size(), atIndex);
    staging.tracks.insert(staging.tracks.begin() + index, std::move(track));
    outIndex = index;
    return true;
}

bool MixEngine::GraphTransaction::removeTrack(int trackIndex, juce::String& error)
{
    if (trackIndex < 0 || trackIndex >= (int) staging.tracks.size())
    {
        error = "track index out of range";
        return false;
    }
    staging.tracks.erase(staging.tracks.begin() + trackIndex);
    return true;
}

bool MixEngine::GraphTransaction::removeTrack(
    const juce::String& trackUid,
    juce::String& error)
{
    for (int i = 0; i < (int) staging.tracks.size(); ++i)
        if (staging.tracks[(size_t) i] != nullptr
            && staging.tracks[(size_t) i]->uid == trackUid)
            return removeTrack(i, error);
    error = "track uid not found: " + trackUid;
    return false;
}

bool MixEngine::GraphTransaction::moveTracks(
    const std::vector<int>& newOrder,
    juce::String& error)
{
    if (newOrder.size() != staging.tracks.size())
    {
        error = "track order must contain every track exactly once";
        return false;
    }
    std::vector<bool> seen(newOrder.size(), false);
    std::vector<std::shared_ptr<Track>> reordered;
    reordered.reserve(newOrder.size());
    for (const auto index : newOrder)
    {
        if (index < 0 || index >= (int) newOrder.size() || seen[(size_t) index])
        {
            error = "track order is not a permutation";
            return false;
        }
        seen[(size_t) index] = true;
        reordered.push_back(staging.tracks[(size_t) index]);
    }
    staging.tracks = std::move(reordered);
    return true;
}

namespace
{
std::vector<std::shared_ptr<tsov::MixEngine::EffectSlot>>* effectsForStagingTarget(
    tsov::MixEngine::StagingGraph& staging,
    const juce::String& target,
    int trackOrBusIndex)
{
    if (target == "effect" || target == "track_effect" || target == "track")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.tracks.size())
            return nullptr;
        return &staging.tracks[(size_t) trackOrBusIndex]->effects;
    }
    if (target == "bus_effect" || target == "bus")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.buses.size())
            return nullptr;
        return &staging.buses[(size_t) trackOrBusIndex]->effects;
    }
    if (target == "master_effect" || target == "master")
        return &staging.masterEffects;
    return nullptr;
}
} // namespace

bool MixEngine::GraphTransaction::insertEffect(
    const juce::String& target,
    int trackOrBusIndex,
    int atIndex,
    std::shared_ptr<EffectSlot> slot,
    juce::String& error)
{
    if (target == "effect" || target == "track_effect" || target == "track")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.tracks.size())
        {
            error = "track effect target not found";
            return false;
        }
        staging.tracks[(size_t) trackOrBusIndex] = engine.cloneTrackForEffectEdit(
            staging.tracks[(size_t) trackOrBusIndex]);
    }
    else if (target == "bus_effect" || target == "bus")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.buses.size())
        {
            error = "bus effect target not found";
            return false;
        }
        staging.buses[(size_t) trackOrBusIndex] = engine.cloneBusForEffectEdit(
            staging.buses[(size_t) trackOrBusIndex]);
    }
    auto* effects = effectsForStagingTarget(staging, target, trackOrBusIndex);
    if (effects == nullptr)
    {
        error = "effect target not found";
        return false;
    }
    if (! engine.prepareEffectSlot(slot, engine.preparationBlockSize(), error))
        return false;
    const auto index = juce::jlimit(0, (int) effects->size(), atIndex);
    effects->insert(effects->begin() + index, std::move(slot));
    return true;
}

bool MixEngine::GraphTransaction::replaceEffect(
    const juce::String& target,
    int trackOrBusIndex,
    int fxIndex,
    std::shared_ptr<EffectSlot> newSlot,
    juce::String& error)
{
    if (target == "effect" || target == "track_effect" || target == "track")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.tracks.size())
        {
            error = "track effect target not found";
            return false;
        }
        staging.tracks[(size_t) trackOrBusIndex] = engine.cloneTrackForEffectEdit(
            staging.tracks[(size_t) trackOrBusIndex]);
    }
    else if (target == "bus_effect" || target == "bus")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.buses.size())
        {
            error = "bus effect target not found";
            return false;
        }
        staging.buses[(size_t) trackOrBusIndex] = engine.cloneBusForEffectEdit(
            staging.buses[(size_t) trackOrBusIndex]);
    }
    auto* effects = effectsForStagingTarget(staging, target, trackOrBusIndex);
    if (effects == nullptr || fxIndex < 0 || fxIndex >= (int) effects->size())
    {
        error = "effect slot index out of range";
        return false;
    }
    if (! engine.prepareEffectSlot(newSlot, engine.preparationBlockSize(), error))
        return false;
    const auto expectedGeneration = (*effects)[(size_t) fxIndex] != nullptr
                                  ? (*effects)[(size_t) fxIndex]->instanceGeneration + 1
                                  : 1;
    newSlot->instanceGeneration = juce::jmax<uint64_t>(
        expectedGeneration, newSlot->instanceGeneration);
    (*effects)[(size_t) fxIndex] = std::move(newSlot);
    return true;
}

bool MixEngine::GraphTransaction::removeEffect(
    const juce::String& target,
    int trackOrBusIndex,
    int fxIndex,
    juce::String& error)
{
    if (target == "effect" || target == "track_effect" || target == "track")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.tracks.size())
        {
            error = "track effect target not found";
            return false;
        }
        staging.tracks[(size_t) trackOrBusIndex] = engine.cloneTrackForEffectEdit(
            staging.tracks[(size_t) trackOrBusIndex]);
    }
    else if (target == "bus_effect" || target == "bus")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.buses.size())
        {
            error = "bus effect target not found";
            return false;
        }
        staging.buses[(size_t) trackOrBusIndex] = engine.cloneBusForEffectEdit(
            staging.buses[(size_t) trackOrBusIndex]);
    }
    auto* effects = effectsForStagingTarget(staging, target, trackOrBusIndex);
    if (effects == nullptr || fxIndex < 0 || fxIndex >= (int) effects->size())
    {
        error = "effect slot index out of range";
        return false;
    }
    effects->erase(effects->begin() + fxIndex);
    return true;
}

bool MixEngine::GraphTransaction::reorderEffects(
    const juce::String& target,
    int trackOrBusIndex,
    const std::vector<int>& order,
    juce::String& error)
{
    if (target == "effect" || target == "track_effect" || target == "track")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.tracks.size())
        {
            error = "track effect target not found";
            return false;
        }
        staging.tracks[(size_t) trackOrBusIndex] = engine.cloneTrackForEffectEdit(
            staging.tracks[(size_t) trackOrBusIndex]);
    }
    else if (target == "bus_effect" || target == "bus")
    {
        if (trackOrBusIndex < 0 || trackOrBusIndex >= (int) staging.buses.size())
        {
            error = "bus effect target not found";
            return false;
        }
        staging.buses[(size_t) trackOrBusIndex] = engine.cloneBusForEffectEdit(
            staging.buses[(size_t) trackOrBusIndex]);
    }
    auto* effects = effectsForStagingTarget(staging, target, trackOrBusIndex);
    if (effects == nullptr || order.size() != effects->size())
    {
        error = "effect order must contain every slot exactly once";
        return false;
    }
    std::vector<bool> seen(order.size(), false);
    std::vector<std::shared_ptr<EffectSlot>> reordered;
    reordered.reserve(order.size());
    for (const auto index : order)
    {
        if (index < 0 || index >= (int) order.size() || seen[(size_t) index])
        {
            error = "effect order is not a permutation";
            return false;
        }
        seen[(size_t) index] = true;
        reordered.push_back((*effects)[(size_t) index]);
    }
    *effects = std::move(reordered);
    return true;
}

bool MixEngine::GraphTransaction::addBus(
    const juce::String& name,
    float gain,
    float pan,
    bool mute,
    int& outIndex,
    juce::String& error,
    const juce::String& uid)
{
    const auto trimmed = name.trim();
    if (trimmed.isEmpty() || trimmed == "master")
    {
        error = "bus name must be non-empty and not master";
        return false;
    }
    for (const auto& bus : staging.buses)
        if (bus != nullptr && bus->name == trimmed)
        {
            error = "bus already exists: " + trimmed;
            return false;
        }

    auto bus = std::make_shared<Bus>();
    bus->uid = uid.isEmpty() ? engine.makeUid("bus") : uid;
    bus->name = trimmed;
    bus->gain = juce::jlimit(0.0f, 2.0f, gain);
    bus->pan = juce::jlimit(-1.0f, 1.0f, pan);
    bus->mute = mute;
    bus->buffer.setSize(2, juce::jmax(1, engine.preparationBlockSize()));
    bus->effectsScratch.setSize(2, juce::jmax(1, engine.preparationBlockSize()));
    staging.buses.push_back(bus);
    outIndex = (int) staging.buses.size() - 1;
    return true;
}

bool MixEngine::GraphTransaction::removeBus(int busIndex, juce::String& error)
{
    if (busIndex < 0 || busIndex >= (int) staging.buses.size())
    {
        error = "bus index out of range";
        return false;
    }
    staging.buses.erase(staging.buses.begin() + busIndex);
    return true;
}

bool MixEngine::GraphTransaction::removeBus(
    const juce::String& busUid,
    juce::String& error)
{
    for (int i = 0; i < (int) staging.buses.size(); ++i)
        if (staging.buses[(size_t) i] != nullptr
            && staging.buses[(size_t) i]->uid == busUid)
            return removeBus(i, error);
    error = "bus uid not found: " + busUid;
    return false;
}

bool MixEngine::GraphTransaction::commit(
    uint64_t& outRevision,
    std::vector<std::shared_ptr<Track>>& retiredTracks,
    std::vector<std::shared_ptr<EffectSlot>>& retiredEffects,
    std::vector<std::shared_ptr<Bus>>& retiredBuses,
    juce::String& error)
{
    if (! engine.commitGraphTransaction(std::move(staging),
                                        outRevision,
                                        retiredTracks,
                                        retiredEffects,
                                        retiredBuses))
    {
        error = "graph transaction commit rejected (stale or invalid staging graph)";
        return false;
    }
    return true;
}

bool MixEngine::commitGraphTransaction(
    StagingGraph&& staged,
    uint64_t& outRevision,
    std::vector<std::shared_ptr<Track>>& retiredTracks,
    std::vector<std::shared_ptr<EffectSlot>>& retiredEffects,
    std::vector<std::shared_ptr<Bus>>& retiredBuses)
{
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    if (staged.baseRevision != publishedRevision.load(std::memory_order_acquire))
        return false;

    for (int i = 0; i < (int) staged.tracks.size(); ++i)
    {
        if (staged.tracks[(size_t) i] == nullptr
            || staged.tracks[(size_t) i]->uid.isEmpty())
            return false;
        for (int j = 0; j < i; ++j)
            if (staged.tracks[(size_t) j]->uid == staged.tracks[(size_t) i]->uid)
                return false;
    }
    for (int i = 0; i < (int) staged.buses.size(); ++i)
    {
        if (staged.buses[(size_t) i] == nullptr
            || staged.buses[(size_t) i]->uid.isEmpty()
            || staged.buses[(size_t) i]->name.isEmpty()
            || staged.buses[(size_t) i]->name == "master")
            return false;
        for (int j = 0; j < i; ++j)
            if (staged.buses[(size_t) j]->uid == staged.buses[(size_t) i]->uid
                || staged.buses[(size_t) j]->name == staged.buses[(size_t) i]->name)
                return false;
    }

    std::vector<std::shared_ptr<EffectSlot>> stagedEffects;
    auto addEffects = [&stagedEffects](const std::vector<std::shared_ptr<EffectSlot>>& effects)
    {
        stagedEffects.insert(stagedEffects.end(), effects.begin(), effects.end());
    };
    for (const auto& track : staged.tracks)
        addEffects(track->effects);
    for (const auto& bus : staged.buses)
        addEffects(bus->effects);
    addEffects(staged.masterEffects);
    for (int i = 0; i < (int) stagedEffects.size(); ++i)
    {
        if (stagedEffects[(size_t) i] == nullptr || stagedEffects[(size_t) i]->uid.isEmpty())
            return false;
        for (int j = 0; j < i; ++j)
            if (stagedEffects[(size_t) j]->uid == stagedEffects[(size_t) i]->uid)
                return false;
    }

    for (const auto& track : staged.tracks)
    {
        const juce::SpinLock::ScopedLockType mixLock(track->mixLock);
        resolveTrackRouting(*track, staged.buses);
    }

    auto snapshot = std::make_shared<GraphSnapshot>();
    snapshot->tracks = staged.tracks;
    snapshot->buses = staged.buses;
    snapshot->masterEffects = staged.masterEffects;
    snapshot->revision = publishedRevision.load(std::memory_order_acquire) + 1;

    const auto oldTracks = controlTracks;
    const auto oldBuses = controlBuses;
    const auto oldMasterEffects = controlMasterEffects;
    std::vector<std::shared_ptr<EffectSlot>> oldEffects;
    for (const auto& track : oldTracks)
        oldEffects.insert(oldEffects.end(), track->effects.begin(), track->effects.end());
    for (const auto& bus : oldBuses)
        oldEffects.insert(oldEffects.end(), bus->effects.begin(), bus->effects.end());
    oldEffects.insert(oldEffects.end(),
                      oldMasterEffects.begin(),
                      oldMasterEffects.end());

    const auto containsTrack = [&staged](const std::shared_ptr<Track>& value)
    {
        return std::find(staged.tracks.begin(), staged.tracks.end(), value)
            != staged.tracks.end();
    };
    const auto containsBus = [&staged](const std::shared_ptr<Bus>& value)
    {
        return std::find(staged.buses.begin(), staged.buses.end(), value)
            != staged.buses.end();
    };
    const auto containsEffect = [&stagedEffects](const std::shared_ptr<EffectSlot>& value)
    {
        return std::find(stagedEffects.begin(), stagedEffects.end(), value)
            != stagedEffects.end();
    };

    retiredTracks.clear();
    retiredEffects.clear();
    retiredBuses.clear();
    for (const auto& track : oldTracks)
        if (! containsTrack(track))
            retiredTracks.push_back(track);
    for (const auto& bus : oldBuses)
        if (! containsBus(bus))
            retiredBuses.push_back(bus);
    for (const auto& effect : oldEffects)
        if (! containsEffect(effect))
            retiredEffects.push_back(effect);

    controlTracks = staged.tracks;
    controlBuses = staged.buses;
    controlMasterEffects = staged.masterEffects;
    publishSnapshot(snapshot);
    outRevision = snapshot->revision;
    preparedSampleRate = 0.0;
    preparedBlockSize = 0;

    {
        const juce::CriticalSection::ScopedLockType retireLockGuard(retireLock);
        RetiredGraphObjects queued;
        queued.tracks = retiredTracks;
        queued.effects = retiredEffects;
        queued.buses = retiredBuses;
        enqueueRetiredLocked(std::move(queued));
    }
    return true;
}

void MixEngine::retireObjects(
    std::vector<std::shared_ptr<Track>> retiredTracks,
    std::vector<std::shared_ptr<EffectSlot>> retiredEffects,
    std::vector<std::shared_ptr<Bus>> retiredBuses)
{
    enqueueRetired(retiredTracks, retiredEffects, retiredBuses);
    drainRetireQueue();
}

void MixEngine::releaseRetiredObject(const std::shared_ptr<Track>& track)
{
    if (track == nullptr || track->externalPins.load(std::memory_order_acquire) != 0)
        return;
    if (track->plugin != nullptr && track->plugin.use_count() == 1)
        track->plugin->releaseResources();
    track->plugin.reset();
    track->audio.reset();
    track->sf2.reset();
    track->notes.clear();
    track->events.clear();
}

void MixEngine::releaseRetiredObject(const std::shared_ptr<EffectSlot>& effect)
{
    if (effect == nullptr || effect->externalPins.load(std::memory_order_acquire) != 0)
        return;
    if (effect->plugin != nullptr)
        effect->plugin->releaseResources();
    if (effect->builtin != nullptr)
        effect->builtin->reset();
    effect->plugin.reset();
    effect->builtin.reset();
    effect->scratch.setSize(0, 0);
}

void MixEngine::releaseRetiredObject(const std::shared_ptr<Bus>& bus)
{
    if (bus == nullptr)
        return;
    bus->buffer.setSize(0, 0);
    bus->effectsScratch.setSize(0, 0);
}

void MixEngine::drainRetireQueue()
{
    if (! waitForAudioFence())
        return;

    RetiredGraphObjects local;
    {
        const juce::CriticalSection::ScopedLockType lock(retireLock);
        local.tracks.swap(retireQueueTracks);
        local.effects.swap(retireQueueEffects);
        local.buses.swap(retireQueueBuses);
    }

    auto uniqueTracks = std::unordered_set<const Track*>();
    auto uniqueEffects = std::unordered_set<const EffectSlot*>();
    auto uniqueBuses = std::unordered_set<const Bus*>();
    RetiredGraphObjects hold;

    for (auto& track : local.tracks)
    {
        if (track != nullptr && ! uniqueTracks.insert(track.get()).second)
            continue;
        if (track != nullptr
            && track->externalPins.load(std::memory_order_acquire) != 0)
        {
            hold.tracks.push_back(track);
            continue;
        }
        releaseRetiredObject(track);
    }

    for (auto& effect : local.effects)
    {
        if (effect != nullptr && ! uniqueEffects.insert(effect.get()).second)
            continue;
        if (effect != nullptr
            && effect->externalPins.load(std::memory_order_acquire) != 0)
        {
            hold.effects.push_back(effect);
            continue;
        }
        releaseRetiredObject(effect);
    }

    for (auto& bus : local.buses)
    {
        if (bus != nullptr && ! uniqueBuses.insert(bus.get()).second)
            continue;
        releaseRetiredObject(bus);
    }

    if (! hold.tracks.empty() || ! hold.effects.empty() || ! hold.buses.empty())
    {
        const juce::CriticalSection::ScopedLockType lock(retireLock);
        enqueueRetiredLocked(std::move(hold));
    }
    else
    {
        retiredCount.store(0, std::memory_order_release);
    }
}

void MixEngine::configure(const Config& config)
{
    cfg = config;
}

bool MixEngine::open(const Config& config, juce::String& error)
{
    cfg = config;
    return openDevice(error);
}

bool MixEngine::openDevice(juce::String& error)
{
    startRenderWorkerPool();

    if (running)
        return true;

    // Fast path for the live transport (explicit device type, output only):
    // AudioDeviceManager::setCurrentAudioDeviceType() sleeps 1500 ms whenever a
    // device is already open, so select the type *before* opening anything.
    if (cfg.deviceTypeSubstring.isNotEmpty() && cfg.inputChannels == 0)
    {
        auto& types = deviceManager.getAvailableDeviceTypes();
        juce::String matchedType;
        for (auto* candidate : types)
        {
            if (candidate->getTypeName().containsIgnoreCase(cfg.deviceTypeSubstring))
            {
                matchedType = candidate->getTypeName();
                break;
            }
        }
        if (matchedType.isEmpty())
        {
            error = "audio device type not found: " + cfg.deviceTypeSubstring;
            return false;
        }

        if (deviceManager.getCurrentAudioDevice() == nullptr)
            deviceManager.setCurrentAudioDeviceType(matchedType, false);
        else
            deviceManager.setCurrentAudioDeviceType(matchedType, true);

        auto* type = deviceManager.getCurrentDeviceTypeObject();
        juce::String wanted;
        if (type != nullptr)
        {
            type->scanForDevices();
            if (cfg.deviceSubstring.isNotEmpty())
            {
                for (const auto& name : type->getDeviceNames(false))
                {
                    if (name.containsIgnoreCase(cfg.deviceSubstring))
                    {
                        wanted = name;
                        break;
                    }
                }
                if (wanted.isEmpty())
                {
                    error = "output device not found: " + cfg.deviceSubstring;
                    deviceManager.closeAudioDevice();
                    return false;
                }
            }
            else
            {
                // No explicit device (portable / no GP-50): pick the system default output for this device type
                const auto outputs = type->getDeviceNames(false);
                if (! outputs.isEmpty())
                {
                    const auto defaultIndex = juce::jlimit(0, outputs.size() - 1, type->getDefaultDeviceIndex(false));
                    wanted = outputs[defaultIndex];
                }
            }
        }

        auto* device = deviceManager.getCurrentAudioDevice();
        auto targetRate = cfg.sampleRate;
        auto targetBlock = cfg.blockSize;
        if (device != nullptr)
        {
            targetRate = chooseSampleRate(device->getAvailableSampleRates(), cfg.sampleRate);
            targetBlock = chooseBufferSize(device->getAvailableBufferSizes(), cfg.blockSize);
        }

        auto setup = deviceManager.getAudioDeviceSetup();
        if (wanted.isNotEmpty())
            setup.outputDeviceName = wanted;
        setup.sampleRate = targetRate;
        setup.bufferSize = targetBlock;

        const auto alreadyMatches = device != nullptr
            && (wanted.isEmpty() || device->getName() == wanted)
            && std::abs(device->getCurrentSampleRate() - targetRate) < 0.5
            && device->getCurrentBufferSizeSamples() == targetBlock;
        if (! alreadyMatches)
        {
            const auto setupError = deviceManager.setAudioDeviceSetup(setup, true);
            if (setupError.isNotEmpty())
            {
                error = "setAudioDeviceSetup: " + setupError;
                deviceManager.closeAudioDevice();
                return false;
            }
        }

        device = deviceManager.getCurrentAudioDevice();
        if (device == nullptr)
        {
            if (error.isEmpty())
                error = "no audio device";
            return false;
        }

        actualSampleRate = device->getCurrentSampleRate();
        actualBlockSize = device->getCurrentBufferSizeSamples();
        deviceManager.addAudioCallback(this);
        running = true;
        return true;
    }

    auto initError = deviceManager.initialiseWithDefaultDevices(cfg.inputChannels, 2);
    if (initError.isNotEmpty() && cfg.inputChannels > 0)
    {
        // Keep the output path usable even when no input device is available.
        initError = deviceManager.initialiseWithDefaultDevices(0, 2);
        if (initError.isEmpty())
            error = "input unavailable; opened output only";
    }
    if (initError.isNotEmpty())
    {
        error = "initialiseWithDefaultDevices: " + initError;
        return false;
    }

    if (cfg.deviceTypeSubstring.isNotEmpty())
    {
        juce::String matchedType;
        auto& types = deviceManager.getAvailableDeviceTypes();
        for (int i = 0; i < types.size(); ++i)
        {
            if (types[i]->getTypeName().containsIgnoreCase(cfg.deviceTypeSubstring))
            {
                matchedType = types[i]->getTypeName();
                break;
            }
        }

        if (matchedType.isEmpty())
        {
            error = "audio device type not found: " + cfg.deviceTypeSubstring;
            deviceManager.closeAudioDevice();
            return false;
        }

        deviceManager.setCurrentAudioDeviceType(matchedType, true);
    }

    auto* device = deviceManager.getCurrentAudioDevice();
    if (device == nullptr)
    {
        error = "no audio device";
        return false;
    }

    const auto targetRate = chooseSampleRate(device->getAvailableSampleRates(), cfg.sampleRate);
    const auto targetBlock = chooseBufferSize(device->getAvailableBufferSizes(), cfg.blockSize);

    if (cfg.deviceSubstring.isNotEmpty())
    {
        juce::String matched;
        auto& types = deviceManager.getAvailableDeviceTypes();
        for (int i = 0; i < types.size() && matched.isEmpty(); ++i)
        {
            auto& type = *types[i];
            type.scanForDevices();
            for (const auto& name : type.getDeviceNames(false))
            {
                if (name.containsIgnoreCase(cfg.deviceSubstring))
                {
                    matched = name;
                    break;
                }
            }
        }

        if (matched.isEmpty())
        {
            error = "output device not found: " + cfg.deviceSubstring;
            deviceManager.closeAudioDevice();
            return false;
        }

        auto setup = deviceManager.getAudioDeviceSetup();
        setup.outputDeviceName = matched;
        setup.sampleRate = targetRate;
        setup.bufferSize = targetBlock;
        const auto setupError = deviceManager.setAudioDeviceSetup(setup, true);
        if (setupError.isNotEmpty())
        {
            error = "setAudioDeviceSetup: " + setupError;
            deviceManager.closeAudioDevice();
            return false;
        }
    }
    else
    {
        auto setup = deviceManager.getAudioDeviceSetup();
        setup.sampleRate = targetRate;
        setup.bufferSize = targetBlock;
        const auto setupError = deviceManager.setAudioDeviceSetup(setup, true);
        if (setupError.isNotEmpty())
            error = "requested format not applied: " + setupError;
    }

    device = deviceManager.getCurrentAudioDevice();
    if (device == nullptr)
    {
        if (error.isEmpty())
            error = "audio device closed during setup";
        return false;
    }

    actualSampleRate = device->getCurrentSampleRate();
    actualBlockSize = device->getCurrentBufferSizeSamples();
    deviceManager.addAudioCallback(this);
    running = true;
    return true;
}

void MixEngine::releaseDevice()
{
    if (! running)
        return;
    deviceManager.removeAudioCallback(this);
    stopRecording();
    deviceManager.closeAudioDevice();
    playing = false;
    running = false;
    // Tracks (plugins / SF2 banks / audio buffers) stay resident on purpose: the
    // next Play re-opens the device without rebuilding the sidecar.
}

void MixEngine::close()
{
    const std::lock_guard<std::mutex> bounceGuard(bounceMutex);
    releaseDevice();
    stopRenderWorkerPool();
    releaseTracks();
}

void MixEngine::releaseTracks()
{
    std::vector<std::shared_ptr<Track>> oldTracks;
    std::vector<std::shared_ptr<Bus>> oldBuses;
    std::vector<std::shared_ptr<EffectSlot>> oldEffects;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        oldTracks.swap(controlTracks);
        oldBuses.swap(controlBuses);
        oldEffects.swap(controlMasterEffects);
        for (const auto& track : oldTracks)
            if (track != nullptr)
                oldEffects.insert(oldEffects.end(), track->effects.begin(), track->effects.end());
        for (const auto& bus : oldBuses)
            if (bus != nullptr)
                oldEffects.insert(oldEffects.end(), bus->effects.begin(), bus->effects.end());
        preparedSampleRate = 0.0;
        preparedBlockSize = 0;
        publishControlGraphLocked();
    }
    retireObjects(std::move(oldTracks), std::move(oldEffects), std::move(oldBuses));
}

int MixEngine::addTrack(std::unique_ptr<juce::AudioPluginInstance> instance,
                        const juce::String& name,
                        float gain,
                        float pan,
                        int noteOffset,
                        bool testPattern)
{
    if (instance == nullptr)
        return -1;

    StagedTrackSource staged;
    staged.plugin = std::move(instance);
    staged.name = name;
    staged.gain = gain;
    staged.pan = pan;
    staged.noteOffset = noteOffset;
    staged.testPattern = testPattern;
    juce::String error;
    if (! prepareTrackSource(staged, error))
    {
        std::cerr << "VST3 track preparation failed: " << error << std::endl;
        return -1;
    }

    preparedSampleRate = 0.0;
    preparedBlockSize = 0;
    auto track = makeTrackFromStaged(std::move(staged), name);
    if (track == nullptr)
        return -1;
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    controlTracks.push_back(track);
    publishControlGraphLocked();
    return (int) controlTracks.size() - 1;
}

int MixEngine::addSf2Track(std::unique_ptr<SF2Synth> synth,
                           const juce::String& name,
                           float gain,
                           float pan,
                           int noteOffset,
                           bool testPattern)
{
    if (synth == nullptr)
        return -1;

    StagedTrackSource staged;
    staged.sf2 = std::move(synth);
    staged.name = name;
    staged.gain = gain;
    staged.pan = pan;
    staged.noteOffset = noteOffset;
    staged.testPattern = testPattern;
    juce::String error;
    if (! prepareTrackSource(staged, error))
    {
        // Preserve the legacy no-font selftest path: the real-time SF2 object
        // remains resident and can be prepared later when a bank is available.
        std::cerr << "SF2 track preparation deferred: " << error << std::endl;
        staged.renderBuffer.setSize(2, juce::jmax(1, preparationBlockSize()));
        staged.renderBuffer.clear();
    }

    preparedSampleRate = 0.0;
    preparedBlockSize = 0;
    auto track = makeTrackFromStaged(std::move(staged), name);
    if (track == nullptr)
        return -1;
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    controlTracks.push_back(track);
    publishControlGraphLocked();
    return (int) controlTracks.size() - 1;
}

int MixEngine::addAudioTrack(std::unique_ptr<juce::AudioBuffer<float>> audio,
                             const juce::String& name,
                             float gain,
                             float pan)
{
    if (audio == nullptr || audio->getNumSamples() <= 0)
        return -1;

    StagedTrackSource staged;
    staged.audio = std::move(audio);
    staged.name = name;
    staged.gain = gain;
    staged.pan = pan;
    juce::String error;
    if (! prepareTrackSource(staged, error))
    {
        std::cerr << "Audio track preparation failed: " << error << std::endl;
        return -1;
    }

    preparedSampleRate = 0.0;
    preparedBlockSize = 0;
    auto track = makeTrackFromStaged(std::move(staged), name);
    if (track == nullptr)
        return -1;
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    controlTracks.push_back(track);
    publishControlGraphLocked();
    return (int) controlTracks.size() - 1;
}

int MixEngine::addDormantTrack(const juce::String& name,
                               float gain,
                               float pan)
{
    StagedTrackSource staged;
    staged.dormant = true;
    staged.name = name;
    staged.gain = gain;
    staged.pan = pan;
    juce::String error;
    if (! prepareTrackSource(staged, error))
    {
        std::cerr << "Dormant track preparation failed: " << error << std::endl;
        return -1;
    }

    auto track = makeTrackFromStaged(std::move(staged), name);
    if (track == nullptr)
        return -1;
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    controlTracks.push_back(track);
    publishControlGraphLocked();
    return (int) controlTracks.size() - 1;
}

void MixEngine::clearTracks()
{
    std::vector<std::shared_ptr<Track>> oldTracks;
    std::vector<std::shared_ptr<EffectSlot>> oldEffects;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        oldTracks = controlTracks;
        oldEffects = controlMasterEffects;
        for (const auto& track : controlTracks)
            if (track != nullptr)
                oldEffects.insert(oldEffects.end(), track->effects.begin(), track->effects.end());
        controlTracks.clear();
        controlMasterEffects.clear();
        preparedSampleRate = 0.0;
        preparedBlockSize = 0;
        publishControlGraphLocked();
    }
    retireObjects(std::move(oldTracks), std::move(oldEffects), {});
}

int MixEngine::trackCount() const
{
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    return (int) controlTracks.size();
}

MixTrackInfo MixEngine::trackInfo(int index) const
{
    MixTrackInfo info;
    std::shared_ptr<Track> track;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (index < 0 || index >= (int) controlTracks.size())
            return info;
        track = controlTracks[(size_t) index];
    }
    if (track == nullptr)
        return info;

    const juce::SpinLock::ScopedLockType lock(track->eventsLock);
    info.name = track->name;
    info.gain = track->gain.load();
    info.pan = track->pan.load();
    info.mute = track->mute.load();
    info.noteCount = (int) track->notes.size();
    return info;
}

float MixEngine::trackPeak(int index) const
{
    std::shared_ptr<Track> track;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (index < 0 || index >= (int) controlTracks.size())
            return 0.0f;
        track = controlTracks[(size_t) index];
    }
    if (track == nullptr)
        return 0.0f;
    return track->peak.load();
}

double MixEngine::trackLastRenderUs(int index) const
{
    std::shared_ptr<Track> track;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (index < 0 || index >= (int) controlTracks.size())
            return 0.0;
        track = controlTracks[(size_t) index];
    }
    return track != nullptr
        ? track->lastRenderUs.load(std::memory_order_acquire)
        : 0.0;
}

void MixEngine::setTrackGain(int index, float gain)
{
    std::shared_ptr<Track> track;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (index >= 0 && index < (int) controlTracks.size())
            track = controlTracks[(size_t) index];
    }
    if (track != nullptr)
        track->gain.store(juce::jlimit(0.0f, 2.0f, gain));
}

void MixEngine::setTrackPan(int index, float pan)
{
    std::shared_ptr<Track> track;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (index >= 0 && index < (int) controlTracks.size())
            track = controlTracks[(size_t) index];
    }
    if (track != nullptr)
        track->pan.store(juce::jlimit(-1.0f, 1.0f, pan));
}

void MixEngine::setTrackMute(int index, bool mute)
{
    std::shared_ptr<Track> track;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (index >= 0 && index < (int) controlTracks.size())
            track = controlTracks[(size_t) index];
    }
    if (track == nullptr)
        return;

    const bool wasMuted = track->mute.load(std::memory_order_acquire);
    if (mute && ! wasMuted)
    {
        track->pendingAllNotesOff.store(true, std::memory_order_release);
        if (track->sf2 != nullptr)
            track->sf2->allNotesOff();
    }
    else if (! mute && wasMuted)
    {
        const juce::SpinLock::ScopedLockType eventLock(track->eventsLock);
        track->eventCursor = eventCursorForSample(
            track->events, playhead.load(std::memory_order_acquire));
    }
    track->mute.store(mute, std::memory_order_release);
}

void MixEngine::setTrackEditorOpen(int trackIndex, bool open)
{
    std::shared_ptr<Track> track;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (trackIndex >= 0 && trackIndex < (int) controlTracks.size())
            track = controlTracks[(size_t) trackIndex];
    }
    if (track != nullptr)
        track->editorOpen.store(open, std::memory_order_release);
}

void MixEngine::setNotes(int index,
                         std::vector<MixNote> notes,
                         std::vector<MixPerfEvent> perfEvents)
{
    std::shared_ptr<Track> selected;
    {
        const juce::CriticalSection::ScopedLockType controlLock(controlMutationLock);
        if (index < 0 || index >= (int) controlTracks.size())
            return;
        selected = controlTracks[(size_t) index];
    }
    if (selected == nullptr)
        return;

    auto& track = *selected;
    const juce::SpinLock::ScopedLockType lock(track.eventsLock);
    track.notes = std::move(notes);
    /* P86d: once a real score arrives, disable testPattern. Otherwise a
       stop -> release_device -> play cycle can replace the score with 32
       one-per-second test notes and sound like the test tone never stopped. */
    track.testPattern = false;
    track.events.clear();
    track.eventCursor = 0;
    track.events.reserve(track.notes.size() * 2 + perfEvents.size());
    for (const auto& note : track.notes)
    {
        if (note.endSample <= note.startSample)
            continue;
        addEvent(track.events, note.startSample,
                 juce::MidiMessage::noteOn(1, note.note, juce::jlimit(0.0f, 1.0f, note.velocity)));
        addEvent(track.events, note.endSample,
                 juce::MidiMessage::noteOff(1, note.note));
    }
    for (auto& perf : perfEvents)
        addEvent(track.events, perf.sample, std::move(perf.message));

    std::stable_sort(track.events.begin(), track.events.end(), [](const MixTimedEvent& a, const MixTimedEvent& b)
    {
        if (a.sample != b.sample)
            return a.sample < b.sample;
        return a.message.isNoteOff() && !b.message.isNoteOff();
    });
    track.midi.ensureSize(midiCapacityFor(track.events.size()));

    track.pendingAllNotesOff.store(true);
    if (track.sf2 != nullptr)
        track.sf2->allNotesOff();

    // Live edits only affect future triggers (N1): skip events already behind
    // the current playhead instead of replaying the whole track.
    track.eventCursor = eventCursorForSample(
        track.events, playhead.load(std::memory_order_acquire));
}

MixEngine::MixTrackMixInfo MixEngine::trackMixInfo(int index) const
{
    MixTrackMixInfo info;
    std::shared_ptr<Track> selected;
    {
        const juce::CriticalSection::ScopedLockType controlLock(controlMutationLock);
        if (index < 0 || index >= (int) controlTracks.size())
            return info;
        selected = controlTracks[(size_t) index];
    }
    if (selected == nullptr)
        return info;

    const auto& track = *selected;
    const juce::SpinLock::ScopedLockType mixGuard(track.mixLock);
    info.busName = track.busName;
    info.sends = track.sends;
    info.automation = track.automation;
    info.folderGain = track.folderGain;
    info.folderAutomation = track.folderAutomation;
    return info;
}

int MixEngine::addBus(const juce::String& name, float gain, float pan, bool mute)
{
    const auto trimmed = name.trim();
    if (trimmed.isEmpty() || trimmed == "master")
        return -1;

    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    for (const auto& existing : controlBuses)
        if (existing->name == trimmed)
            return -1;

    auto bus = std::make_shared<Bus>();
    bus->uid = makeUid("bus");
    bus->name = trimmed;
    bus->gain = juce::jlimit(0.0f, 2.0f, gain);
    bus->pan = juce::jlimit(-1.0f, 1.0f, pan);
    bus->mute = mute;
    bus->buffer.setSize(2, juce::jmax(1, preparationBlockSize()));
    bus->effectsScratch.setSize(2, juce::jmax(1, preparationBlockSize()));
    controlBuses.push_back(bus);
    resolveAllRoutingLocked();
    publishControlGraphLocked();
    return (int) controlBuses.size() - 1;
}

void MixEngine::clearBuses()
{
    std::vector<std::shared_ptr<Bus>> oldBuses;
    std::vector<std::shared_ptr<EffectSlot>> oldEffects;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        oldBuses.swap(controlBuses);
        for (const auto& bus : oldBuses)
            if (bus != nullptr)
                oldEffects.insert(oldEffects.end(), bus->effects.begin(), bus->effects.end());
        resolveAllRoutingLocked();
        publishControlGraphLocked();
    }
    retireObjects({}, std::move(oldEffects), std::move(oldBuses));
}

int MixEngine::busCount() const
{
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    return (int) controlBuses.size();
}

juce::String MixEngine::busName(int busIndex) const
{
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    if (busIndex < 0 || busIndex >= (int) controlBuses.size())
        return {};
    return controlBuses[(size_t) busIndex]->name;
}

int MixEngine::busIndexForName(const juce::String& name) const
{
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    for (int i = 0; i < (int) controlBuses.size(); ++i)
        if (controlBuses[(size_t) i]->name == name)
            return i;
    return -1;
}

MixEngine::MixBusInfo MixEngine::busInfo(int busIndex) const
{
    MixBusInfo info;
    std::shared_ptr<Bus> bus;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        if (busIndex < 0 || busIndex >= (int) controlBuses.size())
            return info;
        bus = controlBuses[(size_t) busIndex];
    }
    if (bus == nullptr)
        return info;
    const juce::SpinLock::ScopedLockType mixGuard(bus->mixLock);
    info.name = bus->name;
    info.gain = bus->gain.load();
    info.pan = bus->pan.load();
    info.mute = bus->mute.load();
    return info;
}

MixEngine::MixBusInfo MixEngine::masterMixInfo() const
{
    MixBusInfo info;
    info.name = "master";
    const juce::SpinLock::ScopedLockType mixGuard(masterMixLock);
    info.gain = masterGain.load();
    info.pan = masterPan.load();
    return info;
}

void MixEngine::setTrackRouting(int trackIndex,
                                const juce::String& newBusName,
                                std::vector<SendSlot> newSends)
{
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    if (trackIndex < 0 || trackIndex >= (int) controlTracks.size())
        return;

    for (auto& send : newSends)
        send.amount = juce::jlimit(0.0f, 2.0f, send.amount);

    auto& track = *controlTracks[(size_t) trackIndex];
    const juce::SpinLock::ScopedLockType mixGuard(track.mixLock);
    track.busName = newBusName.isEmpty() ? juce::String("master") : newBusName;
    track.sends = std::move(newSends);
    resolveTrackRouting(track, controlBuses);
    publishControlGraphLocked();
}

void MixEngine::setTrackAutomation(int trackIndex,
                                   MixAutomation autoData,
                                   float newFolderGain,
                                   std::vector<MixCurvePoint> folderAuto)
{
    const juce::CriticalSection::ScopedLockType controlLock(controlMutationLock);
    if (trackIndex < 0 || trackIndex >= (int) controlTracks.size())
        return;

    auto& track = *controlTracks[(size_t) trackIndex];
    const juce::SpinLock::ScopedLockType mixGuard(track.mixLock);
    track.automation = std::move(autoData);
    track.folderGain = juce::jlimit(0.0f, 2.0f, newFolderGain);
    track.folderAutomation = std::move(folderAuto);
    publishControlGraphLocked();
}

void MixEngine::setBusMix(const juce::String& name,
                          float gain,
                          float pan,
                          bool mute,
                          const MixAutomation* autoData)
{
    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    Bus* target = nullptr;
    for (auto& bus : controlBuses)
        if (bus->name == name)
        {
            target = bus.get();
            break;
        }
    if (target == nullptr)
        return;

    const juce::SpinLock::ScopedLockType mixGuard(target->mixLock);
    target->gain = juce::jlimit(0.0f, 2.0f, gain);
    target->pan = juce::jlimit(-1.0f, 1.0f, pan);
    target->mute = mute;
    if (autoData != nullptr)
        target->automation = *autoData;
    publishControlGraphLocked();
}

void MixEngine::setMasterMix(float gain, float pan, const MixAutomation* autoData)
{
    const juce::SpinLock::ScopedLockType mixGuard(masterMixLock);
    masterGain = juce::jlimit(0.0f, 2.0f, gain);
    masterPan = juce::jlimit(-1.0f, 1.0f, pan);
    if (autoData != nullptr)
        masterAutomation = *autoData;
}

bool MixEngine::addTrackEffect(int trackIndex,
                               std::unique_ptr<juce::AudioPluginInstance> plugin,
                               const juce::String& name,
                               const juce::String& pluginPath,
                               bool bypass)
{
    if (plugin == nullptr)
        return false;

    const auto blockSizeNow = preparationBlockSize();
    auto slot = std::make_shared<EffectSlot>();
    slot->name = name.isEmpty() ? plugin->getName() : name;
    slot->pluginPath = pluginPath;
    slot->plugin = std::move(plugin);
    slot->bypass = bypass;
    juce::ignoreUnused(blockSizeNow);

    GraphTransaction transaction(*this);
    juce::String error;
    if (! transaction.insertEffect("track", trackIndex,
                                   std::numeric_limits<int>::max(), slot, error))
        return false;
    uint64_t revision = 0;
    std::vector<std::shared_ptr<Track>> retiredTracks;
    std::vector<std::shared_ptr<EffectSlot>> retiredEffects;
    std::vector<std::shared_ptr<Bus>> retiredBuses;
    if (! transaction.commit(revision,
                             retiredTracks,
                             retiredEffects,
                             retiredBuses,
                             error))
        return false;
    retireObjects(std::move(retiredTracks),
                  std::move(retiredEffects),
                  std::move(retiredBuses));
    return true;
}

bool MixEngine::addMasterEffect(std::unique_ptr<juce::AudioPluginInstance> plugin,
                                const juce::String& name,
                                const juce::String& pluginPath,
                                bool bypass)
{
    if (plugin == nullptr)
        return false;

    const auto blockSizeNow = preparationBlockSize();
    auto slot = std::make_shared<EffectSlot>();
    slot->name = name.isEmpty() ? plugin->getName() : name;
    slot->pluginPath = pluginPath;
    slot->plugin = std::move(plugin);
    slot->bypass = bypass;
    juce::String error;
    if (! prepareEffectSlot(slot, blockSizeNow, error))
        return false;

    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    controlMasterEffects.push_back(slot);
    publishControlGraphLocked();
    return true;
}

bool MixEngine::addTrackBuiltinEffect(int trackIndex,
                                      std::unique_ptr<BuiltinEffect> builtin,
                                      const juce::String& name,
                                      bool bypass)
{
    if (builtin == nullptr)
        return false;

    const auto blockSizeNow = preparationBlockSize();
    auto slot = std::make_shared<EffectSlot>();
    slot->name = name.isEmpty() ? builtin->getKind() : name;
    slot->pluginPath = builtin->getKind();
    slot->builtin = std::move(builtin);
    slot->bypass = bypass;
    juce::ignoreUnused(blockSizeNow);

    GraphTransaction transaction(*this);
    juce::String error;
    if (! transaction.insertEffect("track", trackIndex,
                                   std::numeric_limits<int>::max(), slot, error))
        return false;
    uint64_t revision = 0;
    std::vector<std::shared_ptr<Track>> retiredTracks;
    std::vector<std::shared_ptr<EffectSlot>> retiredEffects;
    std::vector<std::shared_ptr<Bus>> retiredBuses;
    if (! transaction.commit(revision,
                             retiredTracks,
                             retiredEffects,
                             retiredBuses,
                             error))
        return false;
    retireObjects(std::move(retiredTracks),
                  std::move(retiredEffects),
                  std::move(retiredBuses));
    return true;
}

bool MixEngine::addMasterBuiltinEffect(std::unique_ptr<BuiltinEffect> builtin,
                                       const juce::String& name,
                                       bool bypass)
{
    if (builtin == nullptr)
        return false;

    const auto blockSizeNow = preparationBlockSize();
    auto slot = std::make_shared<EffectSlot>();
    slot->name = name.isEmpty() ? builtin->getKind() : name;
    slot->pluginPath = builtin->getKind();
    slot->builtin = std::move(builtin);
    slot->bypass = bypass;
    juce::String error;
    if (! prepareEffectSlot(slot, blockSizeNow, error))
        return false;

    const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
    controlMasterEffects.push_back(slot);
    publishControlGraphLocked();
    return true;
}

bool MixEngine::addBusEffect(int busIndex,
                             std::unique_ptr<juce::AudioPluginInstance> plugin,
                             const juce::String& name,
                             const juce::String& pluginPath,
                             bool bypass)
{
    if (plugin == nullptr)
        return false;

    const auto blockSizeNow = preparationBlockSize();
    auto slot = std::make_shared<EffectSlot>();
    slot->name = name.isEmpty() ? plugin->getName() : name;
    slot->pluginPath = pluginPath;
    slot->plugin = std::move(plugin);
    slot->bypass = bypass;
    juce::ignoreUnused(blockSizeNow);

    GraphTransaction transaction(*this);
    juce::String error;
    if (! transaction.insertEffect("bus", busIndex,
                                   std::numeric_limits<int>::max(), slot, error))
        return false;
    uint64_t revision = 0;
    std::vector<std::shared_ptr<Track>> retiredTracks;
    std::vector<std::shared_ptr<EffectSlot>> retiredEffects;
    std::vector<std::shared_ptr<Bus>> retiredBuses;
    if (! transaction.commit(revision,
                             retiredTracks,
                             retiredEffects,
                             retiredBuses,
                             error))
        return false;
    retireObjects(std::move(retiredTracks),
                  std::move(retiredEffects),
                  std::move(retiredBuses));
    return true;
}

bool MixEngine::addBusEffect(const juce::String& name,
                             std::unique_ptr<juce::AudioPluginInstance> plugin,
                             const juce::String& effectName,
                             const juce::String& pluginPath,
                             bool bypass)
{
    return addBusEffect(busIndexForName(name), std::move(plugin), effectName, pluginPath, bypass);
}

bool MixEngine::addBusBuiltinEffect(int busIndex,
                                    std::unique_ptr<BuiltinEffect> builtin,
                                    const juce::String& name,
                                    bool bypass)
{
    if (builtin == nullptr)
        return false;

    const auto blockSizeNow = preparationBlockSize();
    auto slot = std::make_shared<EffectSlot>();
    slot->name = name.isEmpty() ? builtin->getKind() : name;
    slot->pluginPath = builtin->getKind();
    slot->builtin = std::move(builtin);
    slot->bypass = bypass;
    juce::ignoreUnused(blockSizeNow);

    GraphTransaction transaction(*this);
    juce::String error;
    if (! transaction.insertEffect("bus", busIndex,
                                   std::numeric_limits<int>::max(), slot, error))
        return false;
    uint64_t revision = 0;
    std::vector<std::shared_ptr<Track>> retiredTracks;
    std::vector<std::shared_ptr<EffectSlot>> retiredEffects;
    std::vector<std::shared_ptr<Bus>> retiredBuses;
    if (! transaction.commit(revision,
                             retiredTracks,
                             retiredEffects,
                             retiredBuses,
                             error))
        return false;
    retireObjects(std::move(retiredTracks),
                  std::move(retiredEffects),
                  std::move(retiredBuses));
    return true;
}

bool MixEngine::addBusBuiltinEffect(const juce::String& name,
                                    std::unique_ptr<BuiltinEffect> builtin,
                                    const juce::String& effectName,
                                    bool bypass)
{
    return addBusBuiltinEffect(busIndexForName(name), std::move(builtin), effectName, bypass);
}

bool MixEngine::setBuiltinEffectParams(const juce::String& target,
                                       int trackIndex,
                                       int fxIndex,
                                       const juce::var& params,
                                       juce::String& error)
{
    auto pinned = pinPlugin(target, trackIndex, fxIndex, error, true);
    if (pinned == nullptr || pinned->getEffectSlot() == nullptr
        || pinned->getEffectSlot()->builtin == nullptr)
    {
        if (error.isEmpty())
            error = "builtin effect slot not found";
        return false;
    }

    if (! params.isVoid() && params.getDynamicObject() == nullptr)
    {
        error = "builtin effect params must be an object";
        return false;
    }

    pinned->getEffectSlot()->builtin->setParams(params);
    return true;
}

bool MixEngine::setEffectBypass(const juce::String& target,
                                int trackIndex,
                                int fxIndex,
                                bool bypass)
{
    std::shared_ptr<EffectSlot> effect;
    {
        const juce::CriticalSection::ScopedLockType lock(controlMutationLock);
        effect = findControlEffectLocked(target, trackIndex, fxIndex);
    }
    if (effect == nullptr)
        return false;
    effect->bypass.store(bypass, std::memory_order_release);
    return true;
}

juce::AudioPluginInstance* MixEngine::findPlugin(const juce::String& target,
                                                 int trackIndex,
                                                 int fxIndex,
                                                 juce::String* outName,
                                                 juce::String* outPath) const
{
    const auto snapshot = currentSnapshot();
    if (snapshot == nullptr)
        return nullptr;

    if (target == "track")
    {
        if (trackIndex < 0 || trackIndex >= (int) snapshot->tracks.size())
            return nullptr;
        auto& track = *snapshot->tracks[(size_t) trackIndex];
        if (outName != nullptr)
            *outName = track.name;
        if (outPath != nullptr && track.plugin != nullptr)
            *outPath = track.plugin->getPluginDescription().fileOrIdentifier;
        return track.plugin.get();
    }

    if (target == "effect")
    {
        if (trackIndex < 0 || trackIndex >= (int) snapshot->tracks.size())
            return nullptr;
        const auto& effects = snapshot->tracks[(size_t) trackIndex]->effects;
        if (fxIndex < 0 || fxIndex >= (int) effects.size())
            return nullptr;
        const auto& effect = *effects[(size_t) fxIndex];
        if (outName != nullptr)
            *outName = effect.name;
        if (outPath != nullptr)
            *outPath = effect.pluginPath;
        return effect.plugin.get();
    }

    if (target == "master_effect")
    {
        if (fxIndex < 0 || fxIndex >= (int) snapshot->masterEffects.size())
            return nullptr;
        const auto& effect = *snapshot->masterEffects[(size_t) fxIndex];
        if (outName != nullptr)
            *outName = effect.name;
        if (outPath != nullptr)
            *outPath = effect.pluginPath;
        return effect.plugin.get();
    }

    if (target == "bus_effect")
    {
        if (trackIndex < 0 || trackIndex >= (int) snapshot->buses.size())
            return nullptr;
        const auto& effects = snapshot->buses[(size_t) trackIndex]->effects;
        if (fxIndex < 0 || fxIndex >= (int) effects.size())
            return nullptr;
        const auto& effect = *effects[(size_t) fxIndex];
        if (outName != nullptr)
            *outName = effect.name;
        if (outPath != nullptr)
            *outPath = effect.pluginPath;
        return effect.plugin.get();
    }

    return nullptr;
}

std::vector<std::shared_ptr<MixEngine::EffectSlot>>*
MixEngine::effectListForTargetLocked(const juce::String& target, int trackIndex)
{
    if (target == "effect" || target == "track_effect" || target == "track")
    {
        if (trackIndex < 0 || trackIndex >= (int) controlTracks.size())
            return nullptr;
        return &controlTracks[(size_t) trackIndex]->effects;
    }
    if (target == "bus_effect" || target == "bus")
    {
        if (trackIndex < 0 || trackIndex >= (int) controlBuses.size())
            return nullptr;
        return &controlBuses[(size_t) trackIndex]->effects;
    }
    if (target == "master_effect" || target == "master")
        return &controlMasterEffects;
    return nullptr;
}

const std::vector<std::shared_ptr<MixEngine::EffectSlot>>*
MixEngine::effectListForTarget(const GraphSnapshot& snapshot,
                               const juce::String& target,
                               int trackIndex) const
{
    if (target == "effect" || target == "track_effect" || target == "track")
    {
        if (trackIndex < 0 || trackIndex >= (int) snapshot.tracks.size())
            return nullptr;
        return &snapshot.tracks[(size_t) trackIndex]->effects;
    }
    if (target == "bus_effect" || target == "bus")
    {
        if (trackIndex < 0 || trackIndex >= (int) snapshot.buses.size())
            return nullptr;
        return &snapshot.buses[(size_t) trackIndex]->effects;
    }
    if (target == "master_effect" || target == "master")
        return &snapshot.masterEffects;
    return nullptr;
}

std::shared_ptr<MixEngine::EffectSlot> MixEngine::findControlEffectLocked(
    const juce::String& target,
    int trackIndex,
    int fxIndex)
{
    auto* effects = effectListForTargetLocked(target, trackIndex);
    if (effects == nullptr || fxIndex < 0 || fxIndex >= (int) effects->size())
        return {};
    return (*effects)[(size_t) fxIndex];
}

bool MixEngine::prepareTrackSource(StagedTrackSource& staged, juce::String& error)
{
    const auto sourceCount = (staged.plugin != nullptr ? 1 : 0)
                           + (staged.sf2 != nullptr ? 1 : 0)
                           + (staged.audio != nullptr ? 1 : 0);
    if (staged.dormant)
    {
        if (sourceCount != 0)
        {
            error = "dormant track must not contain a source";
            return false;
        }
    }
    else if (sourceCount != 1)
    {
        error = "staged track must contain exactly one source";
        return false;
    }
    if (staged.audio != nullptr && staged.audio->getNumSamples() <= 0)
    {
        error = "staged audio source is empty";
        return false;
    }

    const auto rate = preparationSampleRate();
    const auto blockSize = preparationBlockSize();
    if (rate <= 0.0 || blockSize <= 0)
    {
        error = "engine has no valid sample rate or block size";
        return false;
    }

    if (staged.uid.isEmpty())
        staged.uid = makeUid("track");
    staged.generation = juce::jmax<uint64_t>(1, staged.generation);

    if (staged.dormant)
    {
        if (staged.name.isEmpty())
            staged.name = "Dormant";
        staged.renderBuffer.setSize(2, blockSize);
        staged.renderBuffer.clear();
    }
    else if (staged.plugin != nullptr)
    {
        if (staged.name.isEmpty())
            staged.name = staged.plugin->getName();
        staged.plugin->prepareToPlay(rate, blockSize);
        const auto channels = juce::jmax(2, staged.plugin->getTotalNumOutputChannels());
        staged.renderBuffer.setSize(channels, blockSize);

        juce::MidiBuffer silentMidi;
        for (int warmup = 0; warmup < 2; ++warmup)
        {
            staged.renderBuffer.clear();
            staged.plugin->processBlock(staged.renderBuffer, silentMidi);
        }
        staged.renderBuffer.clear();
    }
    else if (staged.sf2 != nullptr)
    {
        if (staged.name.isEmpty())
            staged.name = "SF2";
        if (! staged.sf2->prepare(rate, error))
            return false;
        staged.renderBuffer.setSize(2, blockSize);
        staged.renderBuffer.clear();
    }
    else
    {
        if (staged.name.isEmpty())
            staged.name = "Audio";
        staged.renderBuffer.setSize(2, blockSize);
        staged.renderBuffer.clear();
    }
    staged.preparedSampleRate = rate;
    staged.preparedBlockSize = blockSize;
    return true;
}

bool MixEngine::prepareEffectSlot(std::shared_ptr<EffectSlot>& slot,
                                  int scratchBlockSize,
                                  juce::String& error)
{
    if (slot == nullptr || (slot->plugin == nullptr && slot->builtin == nullptr))
    {
        error = "effect slot has no plugin or builtin";
        return false;
    }
    if (scratchBlockSize <= 0)
    {
        error = "effect scratch block size must be positive";
        return false;
    }

    const auto rate = preparationSampleRate();
    if (rate <= 0.0)
    {
        error = "engine has no valid sample rate";
        return false;
    }
    if (slot->uid.isEmpty())
        slot->uid = makeUid("slot");
    slot->instanceGeneration = juce::jmax<uint64_t>(1, slot->instanceGeneration);
    slot->scratch.setSize(2, scratchBlockSize);

    if (slot->plugin != nullptr)
    {
        if (slot->name.isEmpty())
            slot->name = slot->plugin->getName();
        slot->plugin->prepareToPlay(rate, scratchBlockSize);
        slot->emptyMidi.clear();
        for (int warmup = 0; warmup < 2; ++warmup)
        {
            slot->scratch.clear();
            slot->plugin->processBlock(slot->scratch, slot->emptyMidi);
        }
    }
    else
    {
        if (slot->name.isEmpty())
            slot->name = slot->builtin->getKind();
        slot->builtin->prepare(rate, scratchBlockSize);
        slot->scratch.clear();
        slot->builtin->process(slot->scratch);
    }
    slot->scratch.clear();
    slot->preparedSampleRate = rate;
    slot->preparedBlockSize = scratchBlockSize;
    return true;
}

std::shared_ptr<MixEngine::Track> MixEngine::makeTrackFromStaged(
    StagedTrackSource&& source,
    const juce::String& fallbackName)
{
    auto track = std::make_shared<Track>();
    track->uid = source.uid.isEmpty() ? makeUid("track") : source.uid;
    track->name = source.name.isNotEmpty()
                ? source.name
                : (fallbackName.isNotEmpty() ? fallbackName : juce::String("Track"));
    track->sourceGeneration = juce::jmax<uint64_t>(1, source.generation);
    track->plugin = std::move(source.plugin);
    track->sf2 = std::move(source.sf2);
    track->audio = std::move(source.audio);
    track->gain = juce::jlimit(0.0f, 2.0f, source.gain);
    track->pan = juce::jlimit(-1.0f, 1.0f, source.pan);
    track->testPattern = source.testPattern;
    track->noteOffset = source.noteOffset;
    track->dormant = source.dormant;
    track->preparedSampleRate = source.preparedSampleRate;
    track->preparedBlockSize = source.preparedBlockSize;
    track->pendingAllNotesOff.store(true, std::memory_order_release);

    if (source.renderBuffer.getNumSamples() > 0)
        track->buffer = std::move(source.renderBuffer);
    ensureTrackBuffers(*track, preparationSampleRate(), preparationBlockSize());
    if (track->testPattern.load(std::memory_order_acquire))
        buildTestPattern(*track, preparationSampleRate());
    return track;
}

std::shared_ptr<MixEngine::Track> MixEngine::cloneTrackForSourceReplacement(
    const std::shared_ptr<Track>& oldTrack,
    StagedTrackSource&& source)
{
    if (oldTrack == nullptr)
        return {};

    const auto requestedGeneration = juce::jmax<uint64_t>(
        source.generation, oldTrack->sourceGeneration + 1);
    const auto requestedName = source.name.isNotEmpty() ? source.name : oldTrack->name;
    source.generation = requestedGeneration;
    source.name = requestedName;
    auto replacement = makeTrackFromStaged(std::move(source), oldTrack->name);
    replacement->uid = oldTrack->uid;
    replacement->sourceGeneration = requestedGeneration;

    {
        const juce::SpinLock::ScopedLockType eventLock(oldTrack->eventsLock);
        replacement->notes = oldTrack->notes;
        replacement->events = oldTrack->events;
        replacement->eventCursor = eventCursorForSample(
            replacement->events, playhead.load(std::memory_order_acquire));
        replacement->midi.ensureSize(midiCapacityFor(replacement->events.size()));
    }
    {
        const juce::SpinLock::ScopedLockType mixLock(oldTrack->mixLock);
        replacement->effects = oldTrack->effects;
        replacement->busName = oldTrack->busName;
        replacement->targetBusIndex = oldTrack->targetBusIndex;
        replacement->sends = oldTrack->sends;
        replacement->automation = oldTrack->automation;
        replacement->folderGain = oldTrack->folderGain;
        replacement->folderAutomation = oldTrack->folderAutomation;
    }
    replacement->gain.store(oldTrack->gain.load(std::memory_order_acquire),
                            std::memory_order_release);
    replacement->pan.store(oldTrack->pan.load(std::memory_order_acquire),
                           std::memory_order_release);
    replacement->mute.store(oldTrack->mute.load(std::memory_order_acquire),
                            std::memory_order_release);
    replacement->pendingAllNotesOff.store(true, std::memory_order_release);
    return replacement;
}

std::shared_ptr<MixEngine::Track> MixEngine::cloneTrackForEffectEdit(
    const std::shared_ptr<Track>& oldTrack)
{
    if (oldTrack == nullptr)
        return {};

    auto replacement = std::make_shared<Track>();
    replacement->uid = oldTrack->uid;
    replacement->name = oldTrack->name;
    replacement->sourceGeneration = oldTrack->sourceGeneration;
    replacement->plugin = oldTrack->plugin;
    replacement->sf2 = oldTrack->sf2;
    replacement->audio = oldTrack->audio;
    replacement->gain.store(oldTrack->gain.load(std::memory_order_acquire),
                            std::memory_order_release);
    replacement->pan.store(oldTrack->pan.load(std::memory_order_acquire),
                           std::memory_order_release);
    replacement->mute.store(oldTrack->mute.load(std::memory_order_acquire),
                            std::memory_order_release);
    replacement->editorOpen.store(
        oldTrack->editorOpen.load(std::memory_order_acquire),
        std::memory_order_release);
    replacement->testPattern.store(oldTrack->testPattern.load(std::memory_order_acquire),
                                   std::memory_order_release);
    replacement->noteOffset = oldTrack->noteOffset;
    replacement->preparedSampleRate = oldTrack->preparedSampleRate;
    replacement->preparedBlockSize = oldTrack->preparedBlockSize;
    replacement->pendingAllNotesOff.store(true, std::memory_order_release);

    {
        const juce::SpinLock::ScopedLockType eventLock(oldTrack->eventsLock);
        replacement->notes = oldTrack->notes;
        replacement->events = oldTrack->events;
        replacement->eventCursor = eventCursorForSample(
            replacement->events, playhead.load(std::memory_order_acquire));
        replacement->activeNotes = oldTrack->activeNotes;
        replacement->sustainPedal = oldTrack->sustainPedal;
        replacement->midi.ensureSize(midiCapacityFor(replacement->events.size()));
    }
    {
        const juce::SpinLock::ScopedLockType mixLock(oldTrack->mixLock);
        replacement->effects = oldTrack->effects;
        replacement->busName = oldTrack->busName;
        replacement->targetBusIndex = oldTrack->targetBusIndex;
        replacement->sends = oldTrack->sends;
        replacement->automation = oldTrack->automation;
        replacement->folderGain = oldTrack->folderGain;
        replacement->folderAutomation = oldTrack->folderAutomation;
    }
    ensureTrackBuffers(*replacement,
                       preparationSampleRate(),
                       preparationBlockSize());
    return replacement;
}

std::shared_ptr<MixEngine::Bus> MixEngine::cloneBusForEffectEdit(
    const std::shared_ptr<Bus>& oldBus)
{
    if (oldBus == nullptr)
        return {};

    auto replacement = std::make_shared<Bus>();
    replacement->uid = oldBus->uid;
    replacement->name = oldBus->name;
    replacement->gain.store(oldBus->gain.load(std::memory_order_acquire),
                            std::memory_order_release);
    replacement->pan.store(oldBus->pan.load(std::memory_order_acquire),
                           std::memory_order_release);
    replacement->mute.store(oldBus->mute.load(std::memory_order_acquire),
                            std::memory_order_release);
    {
        const juce::SpinLock::ScopedLockType mixLock(oldBus->mixLock);
        replacement->effects = oldBus->effects;
        replacement->automation = oldBus->automation;
    }
    replacement->buffer.setSize(2, juce::jmax(1, preparationBlockSize()));
    replacement->effectsScratch.setSize(2, juce::jmax(1, preparationBlockSize()));
    replacement->buffer.clear();
    replacement->effectsScratch.clear();
    return replacement;
}

void MixEngine::buildTestPattern(Track& track, double sampleRate)
{
    track.events.clear();
    track.notes.clear();
    track.eventCursor = 0;
    const auto cycle = (int64_t) juce::jmax(1.0, sampleRate);
    for (int i = 0; i < 32; ++i)
    {
        MixNote note;
        note.startSample = (int64_t) i * cycle;
        note.endSample = note.startSample + cycle / 2;
        note.note = juce::jlimit(0, 127, 60 + track.noteOffset);
        note.velocity = 0.8f;
        track.notes.push_back(note);
        addEvent(track.events, note.startSample, juce::MidiMessage::noteOn(1, note.note, note.velocity));
        addEvent(track.events, note.endSample, juce::MidiMessage::noteOff(1, note.note));
    }

    std::stable_sort(track.events.begin(), track.events.end(), [](const MixTimedEvent& a, const MixTimedEvent& b)
    {
        if (a.sample != b.sample)
            return a.sample < b.sample;
        return a.message.isNoteOff() && !b.message.isNoteOff();
    });
    track.midi.ensureSize(midiCapacityFor(track.events.size()));
}

void MixEngine::prepareTracks(double sampleRate, int blockSize)
{
    const auto snapshot = currentSnapshot();
    if (snapshot == nullptr)
        return;

    auto formatMatches = [sampleRate, blockSize](double r, int b)
    {
        return std::abs(r - sampleRate) <= 0.5 && b == blockSize;
    };

    for (auto& track : snapshot->tracks)
    {
        if (track == nullptr)
            continue;
        const bool sourceReady = formatMatches(track->preparedSampleRate, track->preparedBlockSize)
                              && track->buffer.getNumSamples() >= blockSize
                              && track->buffer.getNumChannels() >= 2;
        if (! sourceReady)
        {
            if (track->dormant)
            {
                track->buffer.setSize(2, blockSize);
            }
            else if (track->audio != nullptr)
            {
                track->buffer.setSize(2, blockSize);
            }
            else if (track->sf2 != nullptr)
            {
                juce::String error;
                if (! track->sf2->prepare(sampleRate, error))
                    std::cerr << "SF2 prepare failed: " << error << std::endl;
                track->buffer.setSize(2, blockSize);
            }
            else if (track->plugin != nullptr)
            {
                track->plugin->prepareToPlay(sampleRate, blockSize);
                track->buffer.setSize(juce::jmax(2, track->plugin->getTotalNumOutputChannels()), blockSize);
            }
            track->preparedSampleRate = sampleRate;
            track->preparedBlockSize = blockSize;
        }
        if (track->effectsScratch.getNumChannels() < 2
            || track->effectsScratch.getNumSamples() < blockSize)
            track->effectsScratch.setSize(2, blockSize);
        for (auto& effect : track->effects)
        {
            if (effect == nullptr)
                continue;
            const bool fxReady = formatMatches(effect->preparedSampleRate, effect->preparedBlockSize)
                              && effect->scratch.getNumChannels() >= 2
                              && effect->scratch.getNumSamples() >= blockSize;
            if (! fxReady)
            {
                if (effect->plugin != nullptr)
                    effect->plugin->prepareToPlay(sampleRate, blockSize);
                if (effect->builtin != nullptr)
                    effect->builtin->prepare(sampleRate, blockSize);
                effect->scratch.setSize(2, blockSize);
                effect->preparedSampleRate = sampleRate;
                effect->preparedBlockSize = blockSize;
            }
            effect->emptyMidi.clear();
            effect->scratch.clear();
        }
        track->buffer.clear();
        track->effectsScratch.clear();
        track->peak = 0.0f;
        track->silentBlocks = 0;
        track->lastBlockPeak = 0.0f;
        track->stageActive = false;
        track->eventCursor = 0;
        if (track->testPattern)
            buildTestPattern(*track, sampleRate);
    }

    for (auto& effect : snapshot->masterEffects)
    {
        if (effect == nullptr)
            continue;
        const bool fxReady = formatMatches(effect->preparedSampleRate, effect->preparedBlockSize)
                          && effect->scratch.getNumChannels() >= 2
                          && effect->scratch.getNumSamples() >= blockSize;
        if (! fxReady)
        {
            if (effect->plugin != nullptr)
                effect->plugin->prepareToPlay(sampleRate, blockSize);
            if (effect->builtin != nullptr)
                effect->builtin->prepare(sampleRate, blockSize);
            effect->scratch.setSize(2, blockSize);
            effect->preparedSampleRate = sampleRate;
            effect->preparedBlockSize = blockSize;
        }
        effect->emptyMidi.clear();
        effect->scratch.clear();
    }
    for (auto& bus : snapshot->buses)
    {
        if (bus == nullptr)
            continue;
        if (bus->buffer.getNumChannels() < 2 || bus->buffer.getNumSamples() < blockSize)
            bus->buffer.setSize(2, blockSize);
        if (bus->effectsScratch.getNumChannels() < 2 || bus->effectsScratch.getNumSamples() < blockSize)
            bus->effectsScratch.setSize(2, blockSize);
        bus->buffer.clear();
        bus->effectsScratch.clear();
        for (auto& effect : bus->effects)
        {
            if (effect == nullptr)
                continue;
            const bool fxReady = formatMatches(effect->preparedSampleRate, effect->preparedBlockSize)
                              && effect->scratch.getNumChannels() >= 2
                              && effect->scratch.getNumSamples() >= blockSize;
            if (! fxReady)
            {
                if (effect->plugin != nullptr)
                    effect->plugin->prepareToPlay(sampleRate, blockSize);
                if (effect->builtin != nullptr)
                    effect->builtin->prepare(sampleRate, blockSize);
                effect->scratch.setSize(2, blockSize);
                effect->preparedSampleRate = sampleRate;
                effect->preparedBlockSize = blockSize;
            }
            effect->emptyMidi.clear();
            effect->scratch.clear();
        }
    }
    preparedSampleRate = sampleRate;
    preparedBlockSize = blockSize;
}

void MixEngine::play()
{
    playhead = 0;
    const auto snapshot = currentSnapshot();
    if (snapshot != nullptr)
    {
        for (auto& track : snapshot->tracks)
        {
            if (track == nullptr)
                continue;
            const juce::SpinLock::ScopedLockType lock(track->eventsLock);
            track->eventCursor = 0;
            track->pendingAllNotesOff.store(true, std::memory_order_release);
            if (track->sf2 != nullptr)
                track->sf2->allNotesOff();
        }
    }
    playing = true;
}

void MixEngine::resume()
{
    resetEventCursorsTo(playhead.load());
    playing = true;
}

void MixEngine::pause()
{
    playing = false;
    releaseActiveNotes();
}

void MixEngine::seek(int64_t sample)
{
    const auto target = juce::jmax<int64_t>(0, sample);
    playhead = target;
    resetEventCursorsTo(target);
}

void MixEngine::setLoop(int64_t startSample, int64_t endSample)
{
    if (endSample <= startSample)
    {
        clearLoop();
        return;
    }
    loopStart = juce::jmax<int64_t>(0, startSample);
    loopEnd = endSample;
}

void MixEngine::clearLoop()
{
    loopStart = -1;
    loopEnd = -1;
}

void MixEngine::resetEventCursorsTo(int64_t sample)
{
    const auto snapshot = currentSnapshot();
    if (snapshot == nullptr)
        return;
    for (auto& track : snapshot->tracks)
    {
        if (track == nullptr)
            continue;
        const juce::SpinLock::ScopedLockType lock(track->eventsLock);
        track->eventCursor = eventCursorForSample(track->events, sample);
        track->pendingAllNotesOff.store(true);
        if (track->sf2 != nullptr)
            track->sf2->allNotesOff();
    }
}

void MixEngine::releaseActiveNotes()
{
    const auto snapshot = currentSnapshot();
    if (snapshot == nullptr)
        return;
    for (auto& track : snapshot->tracks)
    {
        if (track == nullptr)
            continue;
        track->pendingAllNotesOff.store(true);
        if (track->sf2 != nullptr)
            track->sf2->allNotesOff();
    }
}

void MixEngine::stop()
{
    playing = false;
    releaseActiveNotes();
    stopRecording();
}

void MixEngine::setMetronome(bool enabled, double newTempoBpm, int num, int den)
{
    metronomeEnabled.store(enabled, std::memory_order_release);

    if (std::isfinite(newTempoBpm) && newTempoBpm > 0.0)
        tempoBpm.store(newTempoBpm, std::memory_order_release);
    if (num > 0)
        timeSigNum.store(num, std::memory_order_release);
    if (den > 0)
        timeSigDen.store(den, std::memory_order_release);
}

void MixEngine::setTempoAndSignature(double newTempoBpm, int num, int den)
{
    if (std::isfinite(newTempoBpm) && newTempoBpm > 0.0)
        tempoBpm.store(newTempoBpm, std::memory_order_release);
    if (num > 0)
        timeSigNum.store(num, std::memory_order_release);
    if (den > 0)
        timeSigDen.store(den, std::memory_order_release);
}

bool MixEngine::startRecording(const juce::File& file, int numChannels, juce::String& error)
{
    stopRecording();

    const auto sampleRateNow = actualSampleRate.load();
    if (sampleRateNow <= 0.0)
    {
        error = "audio device is not running";
        return false;
    }

    recordChannels = juce::jlimit(1, 2, numChannels);
    file.getParentDirectory().createDirectory();
    auto stream = file.createOutputStream();
    if (stream == nullptr)
    {
        error = "cannot create output file: " + file.getFullPathName();
        return false;
    }

    juce::WavAudioFormat format;
    auto* writer = format.createWriterFor(stream.release(),
                                          sampleRateNow,
                                          (unsigned int) recordChannels,
                                          24,
                                          juce::StringPairArray(),
                                          0);
    if (writer == nullptr)
    {
        error = "WAV writer creation failed";
        return false;
    }

    recordThread.startThread();
    recordWriter = std::make_unique<juce::AudioFormatWriter::ThreadedWriter>(writer, recordThread, 32768);
    recordBuffer.setSize(recordChannels, juce::jmax(1, actualBlockSize.load()));
    recordFrames = 0;
    recordDropouts = 0;
    recording = true;
    return true;
}

void MixEngine::stopRecording()
{
    recording = false;
    recordWriter.reset();
    if (recordThread.isThreadRunning())
        recordThread.stopThread(1000);
    recordBuffer.setSize(0, 0);
    recordChannels = 0;
}

void MixEngine::runNull(int blocks)
{
    actualSampleRate = cfg.sampleRate;
    actualBlockSize = cfg.blockSize;
    prepareTracks(cfg.sampleRate, cfg.blockSize);
    playhead = 0;
    playing = true;

    juce::AudioBuffer<float> buffer(2, cfg.blockSize);
    for (int i = 0; i < blocks; ++i)
    {
        renderBlock(buffer, cfg.blockSize);
        frames += cfg.blockSize;
        playhead += cfg.blockSize;
        callbacks += 1;
    }
}

bool MixEngine::offlineBounce(const OfflineBounceRequest& req,
                              OfflineBounceResult& res,
                              juce::String& error)
{
    const std::lock_guard<std::mutex> bounceGuard(bounceMutex);
    const auto bounceStartTicks = juce::Time::getHighResolutionTicks();
    res = {};
    error.clear();

    if (deviceRunning())
    {
        error = "audio device must be released before offline bounce";
        return false;
    }
    if (! std::isfinite(req.durationSec) || req.durationSec <= 0.0)
    {
        error = "duration must be finite and greater than zero";
        return false;
    }
    if (! std::isfinite(req.startSec) || req.startSec < 0.0)
    {
        error = "start must be finite and non-negative";
        return false;
    }
    if (req.bitDepth != 16 && req.bitDepth != 24 && req.bitDepth != 32)
    {
        error = "bit depth must be 16, 24, or 32";
        return false;
    }

    const juce::CriticalSection::ScopedLockType controlGuard(controlMutationLock);
    const auto snapshot = currentSnapshot();
    if (snapshot == nullptr)
    {
        error = "no active graph";
        return false;
    }

    const auto sampleRateNow = actualSampleRate.load(std::memory_order_acquire) > 0.0
        ? actualSampleRate.load(std::memory_order_acquire)
        : cfg.sampleRate;
    const auto blockSizeNow = actualBlockSize.load(std::memory_order_acquire) > 0
        ? actualBlockSize.load(std::memory_order_acquire)
        : cfg.blockSize;
    if (! std::isfinite(sampleRateNow) || sampleRateNow <= 0.0
        || blockSizeNow <= 0)
    {
        error = "offline sample rate/block size is invalid";
        return false;
    }

    const auto totalSamplesDouble = req.durationSec * sampleRateNow;
    if (! std::isfinite(totalSamplesDouble)
        || totalSamplesDouble > (double) std::numeric_limits<int64_t>::max())
    {
        error = "duration is too large";
        return false;
    }
    const auto totalSamples = (int64_t) std::llround(totalSamplesDouble);
    if (totalSamples <= 0)
    {
        error = "duration produced no samples";
        return false;
    }

    const auto startSamplesDouble = req.startSec * sampleRateNow;
    if (! std::isfinite(startSamplesDouble)
        || startSamplesDouble > (double) std::numeric_limits<int64_t>::max())
    {
        error = "start position is too large";
        return false;
    }
    const auto startSample = (int64_t) std::llround(startSamplesDouble);
    const auto trackCount = (int) snapshot->tracks.size();
    std::vector<uint8_t> selectedTracks((size_t) trackCount, 1);
    if (! req.tracksFilter.empty())
    {
        std::fill(selectedTracks.begin(), selectedTracks.end(), (uint8_t) 0);
        for (const auto trackIndex : req.tracksFilter)
        {
            if (trackIndex < 0 || trackIndex >= trackCount)
            {
                error = "track filter index out of range: "
                      + juce::String(trackIndex);
                return false;
            }
            selectedTracks[(size_t) trackIndex] = 1;
        }
    }

    auto outputFile = req.outWavPath.isNotEmpty()
        ? juce::File(req.outWavPath)
        : juce::File();
    if (outputFile != juce::File())
    {
        if (! outputFile.getParentDirectory().createDirectory())
        {
            error = "cannot create output directory: "
                  + outputFile.getParentDirectory().getFullPathName();
            return false;
        }
    }

    auto stemsDirectory = req.stemsDirPath.isNotEmpty()
        ? juce::File(req.stemsDirPath)
        : juce::File();
    if (stemsDirectory != juce::File())
    {
        if (stemsDirectory.existsAsFile()
            || (! stemsDirectory.isDirectory()
                && ! stemsDirectory.createDirectory()))
        {
            error = "cannot create stems directory: "
                  + stemsDirectory.getFullPathName();
            return false;
        }
    }

    juce::WavAudioFormat wavFormat;
    auto createWriter = [&](const juce::File& file)
        -> std::unique_ptr<juce::AudioFormatWriter>
    {
        // P116: JUCE File::createOutputStream() opens existing files without truncating,
        // corrupting the RIFF header on repeated bounces to the same path. Remove & truncate.
        if (file.existsAsFile() && ! file.deleteFile())
        {
            error = "cannot overwrite existing WAV output: " + file.getFullPathName();
            return {};
        }
        auto fileStream = file.createOutputStream();
        if (fileStream == nullptr || fileStream->failedToOpen())
        {
            error = "cannot create WAV output: " + file.getFullPathName();
            return {};
        }
        fileStream->setPosition(0);
        fileStream->truncate();

        std::unique_ptr<juce::OutputStream> stream = std::move(fileStream);
        const auto sampleFormat = req.bitDepth == 32
            ? juce::AudioFormatWriterOptions::SampleFormat::floatingPoint
            : juce::AudioFormatWriterOptions::SampleFormat::integral;
        const auto options = juce::AudioFormatWriterOptions{}
            .withSampleRate(sampleRateNow)
            .withNumChannels(2)
            .withBitsPerSample(req.bitDepth)
            .withSampleFormat(sampleFormat);
        auto writer = wavFormat.createWriterFor(stream, options);
        if (writer == nullptr)
            error = "WAV writer creation failed: " + file.getFullPathName();
        return writer;
    };

    std::unique_ptr<juce::AudioFormatWriter> mixWriter;
    if (outputFile != juce::File())
    {
        mixWriter = createWriter(outputFile);
        if (mixWriter == nullptr)
            return false;
        res.outWavPath = outputFile.getFullPathName();
    }
    res.stemsDirPath = stemsDirectory != juce::File()
        ? stemsDirectory.getFullPathName()
        : juce::String();

    struct StemState
    {
        int trackIndex = -1;
        int resultIndex = -1;
        std::unique_ptr<juce::AudioFormatWriter> writer;
        double sumSquares = 0.0;
        float peak = 0.0f;
        uint64_t sampleCount = 0;
    };

    std::vector<StemState> stemStates;
    for (int i = 0; i < trackCount; ++i)
    {
        if (selectedTracks[(size_t) i] == 0)
            continue;

        OfflineBounceStemResult stem;
        stem.track = i;
        if (snapshot->tracks[(size_t) i] != nullptr)
            stem.name = snapshot->tracks[(size_t) i]->name;
        res.stems.push_back(std::move(stem));

        StemState state;
        state.trackIndex = i;
        state.resultIndex = (int) res.stems.size() - 1;
        if (stemsDirectory != juce::File())
        {
            auto file = stemsDirectory.getChildFile(
                "track_" + juce::String(i) + ".wav");
            state.writer = createWriter(file);
            if (state.writer == nullptr)
                return false;
            res.stems[(size_t) state.resultIndex].wavPath =
                file.getFullPathName();
        }
        stemStates.push_back(std::move(state));
    }

    std::vector<juce::AudioPluginInstance*> offlinePlugins;
    auto addOfflinePlugin =
        [&offlinePlugins](juce::AudioPluginInstance* plugin)
    {
        if (plugin == nullptr
            || std::find(offlinePlugins.begin(),
                         offlinePlugins.end(),
                         plugin) != offlinePlugins.end())
            return;
        offlinePlugins.push_back(plugin);
    };
    auto addEffectPlugins =
        [&addOfflinePlugin](const std::vector<std::shared_ptr<EffectSlot>>& effects)
    {
        for (const auto& effect : effects)
            if (effect != nullptr && effect->plugin != nullptr)
                addOfflinePlugin(effect->plugin.get());
    };

    for (const auto& track : snapshot->tracks)
    {
        if (track == nullptr)
            continue;
        addOfflinePlugin(track->plugin.get());
        addEffectPlugins(track->effects);
    }
    for (const auto& bus : snapshot->buses)
    {
        if (bus == nullptr)
            continue;
        addEffectPlugins(bus->effects);
    }
    addEffectPlugins(snapshot->masterEffects);

    auto restoreRealtime =
        std::unique_ptr<void, std::function<void(void*)>>(
            (void*) 1,
            [&offlinePlugins](void*)
            {
                for (auto* plugin : offlinePlugins)
                    plugin->setNonRealtime(false);
            });
    juce::ignoreUnused(restoreRealtime);
    for (auto* plugin : offlinePlugins)
        plugin->setNonRealtime(true);
    for (auto* plugin : offlinePlugins)
        plugin->reset();
    for (const auto& track : snapshot->tracks)
        if (track != nullptr)
            for (const auto& effect : track->effects)
                if (effect != nullptr && effect->builtin != nullptr)
                    effect->builtin->reset();
    for (const auto& bus : snapshot->buses)
        if (bus != nullptr)
            for (const auto& effect : bus->effects)
                if (effect != nullptr && effect->builtin != nullptr)
                    effect->builtin->reset();
    for (const auto& effect : snapshot->masterEffects)
        if (effect != nullptr && effect->builtin != nullptr)
            effect->builtin->reset();

    const auto wasPlaying = playing.load(std::memory_order_acquire);
    juce::ignoreUnused(wasPlaying);
    const auto savedPlayhead = playhead.load(std::memory_order_acquire);
    const auto savedLoopStart = loopStart.load(std::memory_order_acquire);
    const auto savedLoopEnd = loopEnd.load(std::memory_order_acquire);
    auto restoreTransport =
        std::unique_ptr<void, std::function<void(void*)>>(
            (void*) 1,
            [this, savedPlayhead, savedLoopStart, savedLoopEnd](void*)
            {
                loopStart.store(savedLoopStart, std::memory_order_release);
                loopEnd.store(savedLoopEnd, std::memory_order_release);
                // Export is an explicit transport pause; keep the saved
                // playhead/loop but leave the host parked after completion.
                playing.store(false, std::memory_order_release);
                seek(savedPlayhead);
            });
    juce::ignoreUnused(restoreTransport);

    playing.store(true, std::memory_order_release);
    loopStart.store(0, std::memory_order_release);
    loopEnd.store(0, std::memory_order_release);
    seek(startSample);

    auto masterPeak = 0.0f;
    double masterSumSquares = 0.0;
    uint64_t masterSampleCount = 0;
    auto accumulate =
        [](const juce::AudioBuffer<float>& buffer,
           int numSamples,
           float& peak,
           double& sumSquares,
           uint64_t& sampleCount) -> bool
    {
        const auto channels = juce::jmin(2, buffer.getNumChannels());
        for (int channel = 0; channel < channels; ++channel)
        {
            const auto* samples = buffer.getReadPointer(channel);
            for (int i = 0; i < numSamples; ++i)
            {
                const auto sample = samples[i];
                if (! std::isfinite(sample))
                    return false;
                peak = juce::jmax(peak, std::abs(sample));
                sumSquares += (double) sample * (double) sample;
                ++sampleCount;
            }
        }
        return true;
    };

    const auto toDbfs = [](double linear)
    {
        if (! std::isfinite(linear) || linear <= 0.0)
            return -144.0;
        return juce::jmax(-144.0, 20.0 * std::log10(linear));
    };

    juce::AudioBuffer<float> masterChunk(2, blockSizeNow);
    const ScopedRenderCore bounceCore(performanceCores.empty() ? 0 : performanceCores.front());
    juce::AudioBuffer<float> stemChunk(2, blockSizeNow);
    int64_t renderedSamples = 0;
    while (renderedSamples < totalSamples)
    {
        const auto chunk = (int) juce::jmin<int64_t>(
            (int64_t) blockSizeNow,
            totalSamples - renderedSamples);
        masterChunk.clear();
        renderBlockInternal(masterChunk, chunk, &selectedTracks);
        playhead.fetch_add(chunk, std::memory_order_acq_rel);
        renderedSamples += chunk;

        if (! accumulate(masterChunk,
                         chunk,
                         masterPeak,
                         masterSumSquares,
                         masterSampleCount))
        {
            error = "non-finite master output during offline bounce";
            return false;
        }
        if (mixWriter != nullptr
            && ! mixWriter->writeFromAudioSampleBuffer(masterChunk, 0, chunk))
        {
            error = "failed to write mix WAV";
            return false;
        }

        for (auto& stem : stemStates)
        {
            stemChunk.clear();
            if (stem.trackIndex >= 0
                && stem.trackIndex < (int) snapshot->tracks.size())
            {
                const auto& track = snapshot->tracks[(size_t) stem.trackIndex];
                if (track != nullptr
                    && track->buffer.getNumChannels() >= 2
                    && track->buffer.getNumSamples() >= chunk)
                {
                    for (int channel = 0; channel < 2; ++channel)
                        stemChunk.copyFrom(channel,
                                           0,
                                           track->buffer,
                                           channel,
                                           0,
                                           chunk);
                }
            }

            if (! accumulate(stemChunk,
                             chunk,
                             stem.peak,
                             stem.sumSquares,
                             stem.sampleCount))
            {
                error = "non-finite stem output for track "
                      + juce::String(stem.trackIndex);
                return false;
            }
            if (stem.writer != nullptr
                && ! stem.writer->writeFromAudioSampleBuffer(stemChunk,
                                                             0,
                                                             chunk))
            {
                error = "failed to write stem WAV for track "
                      + juce::String(stem.trackIndex);
                return false;
            }
        }
    }

    const auto masterPeakLinear = (double) masterPeak;
    const auto masterRmsLinear = masterSampleCount > 0
        ? std::sqrt(masterSumSquares / (double) masterSampleCount)
        : 0.0;
    res.durationSec = (double) totalSamples / sampleRateNow;
    res.sampleRate = sampleRateNow;
    res.masterPeakDbfs = toDbfs(masterPeakLinear);
    res.masterRmsDbfs = toDbfs(masterRmsLinear);
    for (const auto& stem : stemStates)
    {
        if (stem.resultIndex < 0
            || stem.resultIndex >= (int) res.stems.size())
            continue;
        auto& resultStem = res.stems[(size_t) stem.resultIndex];
        const auto rms = stem.sampleCount > 0
            ? std::sqrt(stem.sumSquares / (double) stem.sampleCount)
            : 0.0;
        resultStem.peakDbfs = toDbfs((double) stem.peak);
        resultStem.rmsDbfs = toDbfs(rms);
    }

    mixWriter.reset();
    for (auto& stem : stemStates)
        stem.writer.reset();

    const auto elapsedTicks =
        juce::Time::getHighResolutionTicks() - bounceStartTicks;
    const auto ticksPerSecond = juce::Time::getHighResolutionTicksPerSecond();
    res.elapsedMs = ticksPerSecond > 0
        ? (double) elapsedTicks * 1000.0 / (double) ticksPerSecond
        : 0.0;
    return true;
}

bool MixEngine::runTransportNoteReleaseSelfTest(juce::String& error)
{
    MixEngine engine;
    engine.cfg.sampleRate = 48000.0;
    engine.cfg.blockSize = 128;

    auto audio = std::make_unique<juce::AudioBuffer<float>>(2, 8192);
    audio->clear();
    if (engine.addAudioTrack(std::move(audio), "transport-selftest") < 0)
    {
        error = "could not add selftest audio track";
        return false;
    }

    MixNote note;
    note.startSample = 0;
    note.endSample = 4096;
    note.note = 60;
    note.velocity = 0.8f;
    engine.setNotes(0, { note });
    engine.runNull(1);

    auto activeNoteCount = [&engine]()
    {
        size_t count = 0;
        const auto snapshot = engine.currentSnapshot();
        if (snapshot == nullptr || snapshot->tracks.empty())
            return count;
        for (const auto& channelNotes : snapshot->tracks[0]->activeNotes)
            for (const auto active : channelNotes)
                count += active > 0 ? (size_t) 1 : (size_t) 0;
        return count;
    };

    if (activeNoteCount() != 1)
    {
        error = "note-on was not tracked";
        return false;
    }

    const auto parkedPlayhead = engine.playheadSamples();
    if (parkedPlayhead <= 0)
    {
        error = "selftest playhead did not advance";
        return false;
    }

    juce::AudioBuffer<float> block(2, engine.cfg.blockSize);
    engine.pause();
    if (engine.isPlaying())
    {
        error = "pause left transport playing";
        return false;
    }
    engine.renderBlock(block, engine.cfg.blockSize);
    if (activeNoteCount() != 0 || engine.playheadSamples() != parkedPlayhead)
    {
        error = "pause did not drain notes while preserving playhead";
        return false;
    }

    engine.seek(0);
    engine.resume();
    engine.renderBlock(block, engine.cfg.blockSize);
    if (activeNoteCount() != 1)
    {
        error = "resume did not restart event tracking";
        return false;
    }
    engine.stop();
    engine.renderBlock(block, engine.cfg.blockSize);
    if (activeNoteCount() != 0 || engine.isPlaying())
    {
        error = "stop did not drain active notes";
        return false;
    }

    engine.seek(0);
    engine.resume();
    engine.renderBlock(block, engine.cfg.blockSize);
    if (activeNoteCount() != 1)
    {
        error = "seek setup did not restart event tracking";
        return false;
    }
    engine.seek(engine.cfg.blockSize * 2);
    engine.renderBlock(block, engine.cfg.blockSize);
    if (activeNoteCount() != 0)
    {
        error = "seek did not drain active notes";
        return false;
    }

    return true;
}

bool MixEngine::runMetronomeAndMeterSelfTest(juce::String& error)
{
    MixEngine meterEngine;
    meterEngine.cfg.sampleRate = 48000.0;
    meterEngine.cfg.blockSize = 128;

    auto audio = std::make_unique<juce::AudioBuffer<float>>(2, 1024);
    for (int i = 0; i < audio->getNumSamples(); ++i)
    {
        audio->setSample(0, i, 0.8f);
        audio->setSample(1, i, 0.2f);
    }

    if (meterEngine.addAudioTrack(std::move(audio), "meter-selftest", 1.0f, 0.0f) < 0)
    {
        error = "could not add meter selftest track";
        return false;
    }

    meterEngine.setMetronome(false);
    meterEngine.runNull(1);
    if (meterEngine.masterPeakL() <= meterEngine.masterPeakR()
        || meterEngine.masterPeakR() <= 0.0f)
    {
        error = "stereo master meter did not preserve L/R levels";
        return false;
    }

    MixEngine metronomeEngine;
    metronomeEngine.cfg.sampleRate = 48000.0;
    metronomeEngine.cfg.blockSize = 128;
    metronomeEngine.setTempoAndSignature(120.0, 4, 4);
    metronomeEngine.setMetronome(true);
    metronomeEngine.runNull(4);

    const auto left = metronomeEngine.masterPeakL();
    const auto right = metronomeEngine.masterPeakR();
    if (! std::isfinite(left) || ! std::isfinite(right) || left <= 0.0f || right <= 0.0f)
    {
        error = "metronome did not feed stereo master meters";
        return false;
    }

    return true;
}

bool MixEngine::runMixGraphSelfTest(juce::String& error)
{
    constexpr double sampleRate = 48000.0;
    constexpr int blockSize = 128;

    auto makeConstantTrack = [](float left, float right)
    {
        auto audio = std::make_unique<juce::AudioBuffer<float>>(2, blockSize * 4);
        for (int i = 0; i < audio->getNumSamples(); ++i)
        {
            audio->setSample(0, i, left);
            audio->setSample(1, i, right);
        }
        return audio;
    };

    {
        MixEngine engine;
        engine.cfg.sampleRate = sampleRate;
        engine.cfg.blockSize = blockSize;
        if (engine.addAudioTrack(makeConstantTrack(0.25f, 0.25f), "bus-fx") < 0
            || engine.addBus("verb") < 0)
        {
            error = "could not build bus FX selftest graph";
            return false;
        }

        auto parameters = new juce::DynamicObject();
        parameters->setProperty("drive_db", 0.0);
        auto distortion = std::make_unique<BuiltinEffect>("distortion");
        distortion->setParams(juce::var(parameters));
        if (! engine.addBusBuiltinEffect("verb", std::move(distortion), "bus-distortion"))
        {
            error = "could not add bus builtin effect";
            return false;
        }

        MixAutomation automation;
        automation.volume.push_back({ 0, 0.5f });
        automation.pan.push_back({ 0, 1.0f });
        engine.setBusMix("verb", 1.0f, 0.0f, false, &automation);
        engine.setTrackRouting(0, "verb", {});
        engine.runNull(1);

        const auto peak = engine.masterPeak();
        if (! std::isfinite(peak)
            || peak < 0.110f
            || peak > 0.135f
            || engine.masterPeakL() > 0.0001f
            || engine.masterPeakR() <= 0.0f)
        {
            error = "bus routing/FX/automation peak mismatch: " + juce::String(peak, 6);
            return false;
        }
    }

    {
        MixEngine engine;
        engine.cfg.sampleRate = sampleRate;
        engine.cfg.blockSize = blockSize;
        if (engine.addAudioTrack(makeConstantTrack(0.25f, 0.25f), "send") < 0
            || engine.addBus("muted", 1.0f, 0.0f, true) < 0)
        {
            error = "could not build send selftest graph";
            return false;
        }

        MixAutomation trackAutomation;
        trackAutomation.volume.push_back({ 0, 0.5f });
        trackAutomation.pan.push_back({ 0, 1.0f });
        engine.setTrackAutomation(0, trackAutomation, 0.5f, { { 0, 0.5f } });
        engine.setTrackRouting(0, "muted",
                               { { "master", -1, 0.5f } });
        engine.runNull(1);

        const auto peak = engine.masterPeak();
        if (! std::isfinite(peak)
            || peak < 0.014f
            || peak > 0.018f
            || engine.masterPeakL() > 0.0001f
            || engine.masterPeakR() <= 0.0f)
        {
            error = "post-fader send/folder VCA peak mismatch: " + juce::String(peak, 6);
            return false;
        }
    }

    {
        MixEngine engine;
        engine.cfg.sampleRate = sampleRate;
        engine.cfg.blockSize = blockSize;
        if (engine.addAudioTrack(makeConstantTrack(0.25f, 0.25f), "master-auto") < 0)
        {
            error = "could not build master automation selftest graph";
            return false;
        }
        MixAutomation automation;
        automation.volume.push_back({ 0, 0.5f });
        automation.pan.push_back({ 0, -1.0f });
        engine.setMasterMix(1.0f, 0.0f, &automation);
        engine.runNull(1);

        const auto peak = engine.masterPeak();
        if (! std::isfinite(peak)
            || peak < 0.120f
            || peak > 0.130f
            || engine.masterPeakR() > 0.0001f
            || engine.masterPeakL() <= 0.0f)
        {
            error = "master automation peak mismatch: " + juce::String(peak, 6);
            return false;
        }
    }

    {
        MixEngine engine;
        engine.cfg.sampleRate = sampleRate;
        engine.cfg.blockSize = blockSize;
        auto synth = std::make_unique<SF2Synth>();

        const auto font = juce::File::getCurrentWorkingDirectory()
                              .getChildFile("vendor/soundfonts/FluidR3_GM.sf2");
        if (font.existsAsFile())
        {
            juce::String loadError;
            synth->load(font.getFullPathName(), 0, 0, sampleRate,
                        "vendor/fluidsynth/bin/libfluidsynth-3.dll", loadError);
        }

        if (engine.addSf2Track(std::move(synth), "perf") < 0)
        {
            error = "could not add SF2 perf selftest track";
            return false;
        }

        MixNote note;
        note.startSample = 0;
        note.endSample = 32;
        note.note = 60;
        note.velocity = 0.5f;
        std::vector<MixPerfEvent> perf;
        perf.push_back({ 0, juce::MidiMessage::controllerEvent(1, 11, 96) });
        perf.push_back({ 32, juce::MidiMessage::pitchWheel(1, 12000) });
        engine.setNotes(0, { note }, std::move(perf));
        engine.runNull(2);

        if (engine.sf2ControlChangeCount.load() < 1
            || engine.sf2PitchBendCount.load() < 1)
        {
            error = "SF2 CC/PitchBend dispatch was not observed";
            return false;
        }

        const auto snapshot = engine.currentSnapshot();
        if (snapshot == nullptr || snapshot->tracks.empty())
        {
            error = "SF2 selftest track disappeared from active snapshot";
            return false;
        }
        const auto& events = snapshot->tracks[0]->events;
        if (events.size() != 4
            || ! events[2].message.isNoteOff()
            || ! events[3].message.isPitchWheel())
        {
            error = "Perf event merge/same-sample ordering mismatch";
            return false;
        }
    }

    juce::String hotSwapError;
    if (! runHotSwapStressSelfTest(hotSwapError))
    {
        error = "hot-swap stress selftest failed: " + hotSwapError;
        return false;
    }

    return true;
}

bool MixEngine::runParallelRenderAndOfflineBounceSelfTest(juce::String& error)
{
    constexpr double sampleRate = 48000.0;
    constexpr int blockSize = 128;
    MixEngine engine;
    engine.cfg.sampleRate = sampleRate;
    engine.cfg.blockSize = blockSize;

    auto makeConstantAudio = [](float value)
    {
        auto audio = std::make_unique<juce::AudioBuffer<float>>(2, 8192);
        for (int i = 0; i < audio->getNumSamples(); ++i)
        {
            audio->setSample(0, i, value);
            audio->setSample(1, i, value);
        }
        return audio;
    };

    if (engine.addAudioTrack(makeConstantAudio(0.25f), "parallel-left") < 0
        || engine.addAudioTrack(makeConstantAudio(0.25f), "parallel-right") < 0)
    {
        error = "could not create parallel render selftest tracks";
        return false;
    }

    engine.runNull(1);
    if (engine.trackPeak(0) <= 0.0f
        || engine.trackPeak(1) <= 0.0f
        || engine.masterPeak() < 0.49f
        || ! std::isfinite(engine.trackLastRenderUs(0))
        || ! std::isfinite(engine.trackLastRenderUs(1))
        || ! std::isfinite(engine.renderLoad())
        || ! std::isfinite(engine.peakRenderLoad())
        || engine.peakRenderLoad() < 0.0
        || ! std::isfinite(engine.budgetUs())
        || engine.budgetUs() <= 0.0)
    {
        error = "parallel track render/mix/load measurement failed";
        return false;
    }

    engine.stop();
    engine.seek(0);
    const auto tempDirectory = juce::File::getCurrentWorkingDirectory()
        .getChildFile("work")
        .getChildFile("tsov-host-parallel-bounce-selftest");
    tempDirectory.deleteRecursively();
    if (! tempDirectory.createDirectory())
    {
        error = "could not create offline bounce selftest directory";
        return false;
    }
    auto cleanup =
        std::unique_ptr<void, std::function<void(void*)>>(
            (void*) 1,
            [tempDirectory](void*)
            {
                tempDirectory.deleteRecursively();
            });
    juce::ignoreUnused(cleanup);

    OfflineBounceRequest request;
    request.outWavPath = tempDirectory.getChildFile("mix.wav").getFullPathName();
    request.stemsDirPath = tempDirectory.getChildFile("stems").getFullPathName();
    request.durationSec = 0.05;
    request.bitDepth = 16;

    OfflineBounceResult result;
    juce::String bounceError;
    if (! engine.offlineBounce(request, result, bounceError))
    {
        error = "offline bounce selftest failed: " + bounceError;
        return false;
    }

    const auto expectedSamples =
        (juce::int64) std::llround(request.durationSec * sampleRate);
    const auto mixFile = juce::File(request.outWavPath);
    const auto stemFile = juce::File(result.stemsDirPath).getChildFile("track_0.wav");
    if (! mixFile.existsAsFile()
        || mixFile.getSize() <= 44
        || ! stemFile.existsAsFile()
        || stemFile.getSize() <= 44
        || result.stems.size() != 2
        || result.sampleRate != sampleRate
        || result.durationSec <= 0.0
        || ! std::isfinite(result.elapsedMs)
        || result.elapsedMs <= 0.0
        || ! std::isfinite(result.masterPeakDbfs)
        || ! std::isfinite(result.masterRmsDbfs)
        || result.masterPeakDbfs <= -100.0
        || result.masterRmsDbfs <= -100.0)
    {
        error = "offline bounce output or master statistics invalid";
        return false;
    }
    for (const auto& stem : result.stems)
    {
        if (! std::isfinite(stem.peakDbfs)
            || ! std::isfinite(stem.rmsDbfs)
            || stem.peakDbfs <= -100.0
            || stem.rmsDbfs <= -100.0)
        {
            error = "offline bounce stem statistics are invalid";
            return false;
        }
    }

    OfflineBounceRequest statsOnlyRequest;
    statsOnlyRequest.durationSec = 0.01;
    statsOnlyRequest.bitDepth = 16;
    OfflineBounceResult statsOnlyResult;
    if (! engine.offlineBounce(statsOnlyRequest,
                               statsOnlyResult,
                               bounceError)
        || statsOnlyResult.stems.size() != 2
        || ! std::isfinite(statsOnlyResult.masterPeakDbfs)
        || ! std::isfinite(statsOnlyResult.masterRmsDbfs)
        || statsOnlyResult.masterPeakDbfs <= -100.0
        || statsOnlyResult.stems[0].peakDbfs <= -100.0)
    {
        error = "stats-only offline bounce failed: " + bounceError;
        return false;
    }

    juce::WavAudioFormat wavFormat;
    std::unique_ptr<juce::InputStream> input = mixFile.createInputStream();
    std::unique_ptr<juce::AudioFormatReader> reader(
        wavFormat.createReaderFor(input.release(), true));
    if (reader == nullptr
        || reader->numChannels != 2
        || reader->bitsPerSample != 16
        || reader->lengthInSamples != expectedSamples)
    {
        error = "offline bounce WAV metadata mismatch";
        return false;
    }

    juce::AudioBuffer<float> decoded(2, (int) expectedSamples);
    if (! reader->read(&decoded, 0, (int) expectedSamples, 0, true, true)
        || decoded.getMagnitude(0, 0, decoded.getNumSamples()) < 0.49f
        || decoded.getMagnitude(1, 0, decoded.getNumSamples()) < 0.49f)
    {
        error = "offline bounce WAV samples were not mixed correctly";
        return false;
    }
    reader.reset();

    // P116: repeat bounce to the exact same path with different bit depth & duration.
    OfflineBounceRequest overwriteReq;
    overwriteReq.outWavPath = request.outWavPath;
    overwriteReq.durationSec = 0.03;
    overwriteReq.bitDepth = 24;
    OfflineBounceResult overwriteRes;
    if (! engine.offlineBounce(overwriteReq, overwriteRes, bounceError))
    {
        error = "offline bounce overwrite failed: " + bounceError;
        return false;
    }
    std::unique_ptr<juce::InputStream> overwriteInput = mixFile.createInputStream();
    std::unique_ptr<juce::AudioFormatReader> overwriteReader(
        wavFormat.createReaderFor(overwriteInput.release(), true));
    const auto expectedOverwriteSamples =
        (juce::int64) std::llround(overwriteReq.durationSec * sampleRate);
    if (overwriteReader == nullptr
        || overwriteReader->numChannels != 2
        || overwriteReader->bitsPerSample != 24
        || overwriteReader->lengthInSamples != expectedOverwriteSamples)
    {
        error = "offline bounce overwrite WAV header verification failed";
        return false;
    }

    return true;
}

bool MixEngine::runHotSwapStressSelfTest(juce::String& error)
{
    constexpr double sampleRate = 48000.0;
    constexpr int blockSize = 128;
    MixEngine engine;
    engine.cfg.sampleRate = sampleRate;
    engine.cfg.blockSize = blockSize;
    engine.actualSampleRate.store(sampleRate);
    engine.actualBlockSize.store(blockSize);

    auto makeAudio = []()
    {
        auto audio = std::make_unique<juce::AudioBuffer<float>>(2, 32768);
        for (int i = 0; i < audio->getNumSamples(); ++i)
        {
            const auto value = (float) std::sin(
                juce::MathConstants<double>::twoPi * 220.0
                * (double) i / sampleRate) * 0.05f;
            audio->setSample(0, i, value);
            audio->setSample(1, i, value);
        }
        return audio;
    };

    if (engine.addAudioTrack(makeAudio(), "stress-root") < 0)
    {
        error = "could not create initial audio track";
        return false;
    }
    engine.runNull(1);

    std::atomic<bool> stopRender { false };
    std::atomic<bool> renderBreach { false };
    std::thread renderThread([&engine, &stopRender, &renderBreach]
    {
        juce::AudioBuffer<float> buffer(2, blockSize);
        while (! stopRender.load(std::memory_order_acquire))
        {
            engine.renderBlock(buffer, blockSize);
            if (! std::isfinite(engine.masterPeak()))
                renderBreach.store(true, std::memory_order_release);
            std::this_thread::yield();
        }
    });

    // A manual render loop has no device callback, so mark the engine running
    // for the duration of the stress test; the same AudioCallbackGuard then
    // proves that retire waits for the renderer just like a real device.
    engine.running.store(true, std::memory_order_release);

    auto makeBuiltinSlot = []()
    {
        auto slot = std::make_shared<EffectSlot>();
        slot->builtin = std::make_unique<BuiltinEffect>("gain");
        slot->pluginPath = "gain";
        return slot;
    };

    {
        GraphTransaction setup(engine);
        juce::String setupError;
        uint64_t revision = 0;
        std::vector<std::shared_ptr<Track>> retiredTracks;
        std::vector<std::shared_ptr<EffectSlot>> retiredEffects;
        std::vector<std::shared_ptr<Bus>> retiredBuses;
        const auto inserted = setup.insertEffect("track", 0, 0,
                                                 makeBuiltinSlot(), setupError);
        const auto committed = inserted
            && setup.commit(revision,
                            retiredTracks,
                            retiredEffects,
                            retiredBuses,
                            setupError);
        if (! committed)
        {
            stopRender.store(true, std::memory_order_release);
            renderThread.join();
            engine.running.store(false, std::memory_order_release);
            error = setupError.isNotEmpty() ? setupError : "pin setup transaction failed";
            return false;
        }
        engine.retireObjects(std::move(retiredTracks),
                             std::move(retiredEffects),
                             std::move(retiredBuses));

        auto pinned = engine.pinPlugin("effect", 0, 0, setupError, true);
        if (pinned == nullptr || pinned->getEffectSlot() == nullptr
            || pinned->getEffectSlot()->builtin == nullptr)
        {
            stopRender.store(true, std::memory_order_release);
            renderThread.join();
            engine.running.store(false, std::memory_order_release);
            error = setupError.isNotEmpty() ? setupError : "exclusive pin failed";
            return false;
        }
    }

    for (int operation = 0; operation < 120; ++operation)
    {
        GraphTransaction transaction(engine);
        uint64_t revision = 0;
        std::vector<std::shared_ptr<Track>> retiredTracks;
        std::vector<std::shared_ptr<EffectSlot>> retiredEffects;
        std::vector<std::shared_ptr<Bus>> retiredBuses;
        juce::String operationError;
        bool ok = true;

        StagedTrackSource replacement;
        replacement.audio = makeAudio();
        replacement.name = "stress-replaced";
        ok = transaction.replaceTrackSource(0, std::move(replacement), operationError);

        if (ok)
            ok = transaction.insertEffect("track", 0, 0,
                                          makeBuiltinSlot(), operationError);
        if (ok)
            ok = transaction.insertEffect("track", 0, 1,
                                          makeBuiltinSlot(), operationError);
        if (ok)
            ok = transaction.replaceEffect("track", 0, 0,
                                           makeBuiltinSlot(), operationError);
        if (ok)
        {
            std::vector<int> effectOrder;
            for (int i = (int) transaction.getStagingGraph().tracks[0]->effects.size() - 1;
                 i >= 0;
                 --i)
                effectOrder.push_back(i);
            ok = transaction.reorderEffects("track", 0, effectOrder, operationError);
        }
        const auto effectsToRemove = transaction.getStagingGraph().tracks[0]->effects.size();
        for (size_t i = 0; ok && i < effectsToRemove; ++i)
            ok = transaction.removeEffect("track", 0, 0, operationError);

        if (ok)
        {
            StagedTrackSource inserted;
            inserted.audio = makeAudio();
            inserted.name = "stress-inserted";
            int insertedIndex = -1;
            ok = transaction.insertTrack(
                juce::jmin(1, (int) transaction.getStagingGraph().tracks.size()),
                std::move(inserted), insertedIndex, operationError);
        }
        if (ok)
        {
            std::vector<int> order;
            for (int i = (int) transaction.getStagingGraph().tracks.size() - 1; i >= 0; --i)
                order.push_back(i);
            ok = transaction.moveTracks(order, operationError);
        }
        if (ok && transaction.getStagingGraph().tracks.size() > 1)
            ok = transaction.removeTrack(
                (int) transaction.getStagingGraph().tracks.size() - 1,
                operationError);
        if (ok)
        {
            int busIndex = -1;
            ok = transaction.addBus("stress-bus-" + juce::String(operation),
                                    1.0f, 0.0f, false,
                                    busIndex, operationError,
                                    "stress-bus-uid-" + juce::String(operation));
        }
        if (ok)
        {
            const auto busUid = "stress-bus-uid-" + juce::String(operation);
            ok = transaction.removeBus(busUid, operationError);
        }

        if (ok)
            ok = transaction.commit(revision,
                                    retiredTracks,
                                    retiredEffects,
                                    retiredBuses,
                                    operationError);
        if (ok)
            engine.retireObjects(std::move(retiredTracks),
                                 std::move(retiredEffects),
                                 std::move(retiredBuses));

        const auto snapshot = engine.currentSnapshot();
        if (! ok
            || snapshot == nullptr
            || snapshot->revision != engine.graphRevision()
            || engine.retiredObjectCount() != 0)
        {
            stopRender.store(true, std::memory_order_release);
            renderThread.join();
            engine.running.store(false, std::memory_order_release);
            error = operationError.isNotEmpty()
                  ? operationError
                  : "graph revision or retire queue invariant failed at operation "
                    + juce::String(operation);
            return false;
        }
        for (const auto& track : snapshot->tracks)
            if (track == nullptr)
            {
                stopRender.store(true, std::memory_order_release);
                renderThread.join();
                engine.running.store(false, std::memory_order_release);
                error = "null track in active snapshot";
                return false;
            }
    }

    stopRender.store(true, std::memory_order_release);
    renderThread.join();
    engine.running.store(false, std::memory_order_release);

    if (renderBreach.load(std::memory_order_acquire))
    {
        error = "non-finite output observed by concurrent render loop";
        return false;
    }
    if (engine.retiredObjectCount() != 0)
    {
        error = "retire queue did not drain";
        return false;
    }
    return true;
}

void MixEngine::audioDeviceAboutToStart(juce::AudioIODevice* device)
{
    if (device == nullptr)
        return;
    const auto rate = device->getCurrentSampleRate();
    const auto block = device->getCurrentBufferSizeSamples();
    actualSampleRate = rate;
    actualBlockSize = block;
    // Reuse already-prepared plugins/SF2 banks on acquire_device so opening
    // plugin windows or toggling transport does not re-init Kontakt on the UI thread.
    if (std::abs(rate - preparedSampleRate) <= 0.5 && block == preparedBlockSize)
        return;

    const auto snapshot = currentSnapshot();
    bool allPrepared = (snapshot != nullptr);
    if (allPrepared)
    {
        auto matches = [rate, block](double r, int b)
        {
            return std::abs(r - rate) <= 0.5 && b == block;
        };
        for (const auto& track : snapshot->tracks)
        {
            if (track == nullptr)
                continue;
            if (! matches(track->preparedSampleRate, track->preparedBlockSize)
                || track->buffer.getNumChannels() < 2
                || track->buffer.getNumSamples() < block)
            {
                allPrepared = false;
                break;
            }
            for (const auto& fx : track->effects)
            {
                if (fx != nullptr && (! matches(fx->preparedSampleRate, fx->preparedBlockSize)
                                      || fx->scratch.getNumChannels() < 2
                                      || fx->scratch.getNumSamples() < block))
                {
                    allPrepared = false;
                    break;
                }
            }
            if (! allPrepared)
                break;
        }
        if (allPrepared)
        {
            for (const auto& bus : snapshot->buses)
            {
                if (bus == nullptr)
                    continue;
                for (const auto& fx : bus->effects)
                {
                    if (fx != nullptr && (! matches(fx->preparedSampleRate, fx->preparedBlockSize)
                                          || fx->scratch.getNumChannels() < 2
                                          || fx->scratch.getNumSamples() < block))
                    {
                        allPrepared = false;
                        break;
                    }
                }
                if (! allPrepared)
                    break;
            }
        }
        if (allPrepared)
        {
            for (const auto& fx : snapshot->masterEffects)
            {
                if (fx != nullptr && (! matches(fx->preparedSampleRate, fx->preparedBlockSize)
                                      || fx->scratch.getNumChannels() < 2
                                      || fx->scratch.getNumSamples() < block))
                {
                    allPrepared = false;
                    break;
                }
            }
        }
    }

    prepareTracks(rate, block);

    // Plugins often allocate/reset DSP state on their first processBlock. Do one
    // silent block now, before the transport starts, so the first audible block
    // does not overrun the device buffer (observed as a single xrun at ~90 ms).
    if (! allPrepared && snapshot != nullptr && ! snapshot->tracks.empty() && actualBlockSize.load() > 0)
    {
        juce::AudioBuffer<float> warmup(2, actualBlockSize.load());
        const auto wasPlaying = playing.load(std::memory_order_acquire);
        const auto savedPlayhead = playhead.load(std::memory_order_acquire);
        playing.store(false, std::memory_order_release);
        renderBlock(warmup, actualBlockSize.load());
        playhead.store(savedPlayhead, std::memory_order_release);
        resetEventCursorsTo(savedPlayhead);
        playing.store(wasPlaying, std::memory_order_release);
    }
}

void MixEngine::audioDeviceStopped()
{
}

void MixEngine::audioDeviceIOCallbackWithContext(const float* const* inputChannelData,
                                                 int numInputChannels,
                                                 float* const* outputChannelData,
                                                 int numOutputChannels,
                                                 int numSamples,
                                                 const juce::AudioIODeviceCallbackContext&)
{
    if (numOutputChannels <= 0 || outputChannelData == nullptr)
        return;

    if (inputChannelData != nullptr && numInputChannels > 0)
    {
        float peak = 0.0f;
        for (int channel = 0; channel < numInputChannels; ++channel)
        {
            const auto* data = inputChannelData[channel];
            if (data == nullptr)
                continue;
            for (int i = 0; i < numSamples; ++i)
                peak = juce::jmax(peak, std::abs(data[i]));
        }
        if (peak > inputPeakValue.load())
            inputPeakValue = peak;

        if (recording.load() && recordWriter != nullptr)
        {
            if (recordBuffer.getNumSamples() < numSamples || recordBuffer.getNumChannels() != recordChannels)
                recordBuffer.setSize(recordChannels, numSamples, false, false, true);
            recordBuffer.clear();
            for (int channel = 0; channel < recordChannels; ++channel)
            {
                const auto sourceChannel = juce::jmin(channel, numInputChannels - 1);
                const auto* input = inputChannelData[sourceChannel];
                if (input != nullptr)
                    recordBuffer.copyFrom(channel, 0, input, numSamples);
            }

            if (recordWriter->write(recordBuffer.getArrayOfReadPointers(), numSamples))
                recordFrames += numSamples;
            else
                recordDropouts += 1;
        }
    }

    int rendered = 0;
    while (rendered < numSamples)
    {
        auto loopBegin = loopStart.load();
        auto loopFinish = loopEnd.load();
        if (playing.load() && loopFinish > loopBegin && playhead.load() >= loopFinish)
        {
            playhead = loopBegin;
            resetEventCursorsTo(loopBegin);
        }

        int chunk = numSamples - rendered;
        if (playing.load() && loopFinish > loopBegin && playhead.load() < loopFinish)
            chunk = (int) juce::jmin<int64_t>((int64_t) chunk, loopFinish - playhead.load());
        const auto preparedBlock = actualBlockSize.load();
        if (preparedBlock > 0)
            chunk = juce::jmin(chunk, preparedBlock);

        if (chunk <= 0)
            break;

        juce::AudioBuffer<float> segment(outputChannelData, numOutputChannels, rendered, chunk);
        renderBlock(segment, chunk);
        rendered += chunk;
        if (playing.load())
            playhead += chunk;
    }

    if (cfg.monitorInput && inputChannelData != nullptr && numInputChannels > 0)
    {
        for (int channel = 0; channel < numOutputChannels; ++channel)
        {
            const auto sourceChannel = juce::jmin(channel, numInputChannels - 1);
            const auto* input = inputChannelData[sourceChannel];
            if (input == nullptr)
                continue;
            auto* output = outputChannelData[channel];
            for (int i = 0; i < numSamples; ++i)
                output[i] += input[i] * 0.8f;
        }
    }

    frames += numSamples;
    callbacks += 1;
}

void MixEngine::processEffects(const std::vector<std::shared_ptr<EffectSlot>>& effects,
                               juce::AudioBuffer<float>& buffer)
{
    for (const auto& effect : effects)
    {
        if (effect == nullptr || effect->bypass.load())
            continue;

        SlotInFlightGuard guard(*effect);
        if (! guard.isSafe())
            continue;

        if (effect->plugin != nullptr)
        {
            if (effect->plugin->isSuspended())
                continue;

            effect->emptyMidi.clear();
            effect->plugin->processBlock(buffer, effect->emptyMidi);
        }
        else if (effect->builtin != nullptr)
        {
            effect->builtin->process(buffer);
        }
    }
}

void MixEngine::mixMetronome(juce::AudioBuffer<float>& buffer, int numSamples, bool isPlaying)
{
    if (! isPlaying || ! metronomeEnabled.load(std::memory_order_acquire))
        return;

    const auto rate = actualSampleRate.load(std::memory_order_relaxed);
    const auto bpm = tempoBpm.load(std::memory_order_relaxed);
    const auto numerator = juce::jmax(1, timeSigNum.load(std::memory_order_relaxed));
    const auto denominator = juce::jmax(1, timeSigDen.load(std::memory_order_relaxed));
    if (rate <= 0.0 || bpm <= 0.0)
        return;

    const auto samplesPerBeat = rate * (60.0 / bpm) * (4.0 / (double) denominator);
    if (! std::isfinite(samplesPerBeat) || samplesPerBeat <= 0.0)
        return;

    const auto startSample = playhead.load(std::memory_order_relaxed);
    const auto channels = juce::jmin(2, buffer.getNumChannels());
    constexpr double clickAmplitude = 0.25;
    constexpr double clickDecaySeconds = 0.025;

    for (int i = 0; i < numSamples; ++i)
    {
        const auto samplePosition = (double) (startSample + i);
        const auto beatIndex = (int64_t) std::floor(samplePosition / samplesPerBeat);
        const auto beatStart = (double) beatIndex * samplesPerBeat;
        const auto elapsedSeconds = (samplePosition - beatStart) / rate;
        if (elapsedSeconds < 0.0)
            continue;

        const auto beatInBar = (int) (beatIndex % numerator);
        const auto frequency = beatInBar == 0 ? 1500.0 : 1000.0;
        const auto phase = juce::MathConstants<double>::twoPi * frequency * elapsedSeconds;
        const auto click = clickAmplitude
                         * std::sin(phase)
                         * std::exp(-elapsedSeconds / clickDecaySeconds);

        for (int channel = 0; channel < channels; ++channel)
            buffer.addSample(channel, i, (float) click);
    }
}

bool MixEngine::hasActiveNotesOrPedal(const Track& track)
{
    for (const auto& channelNotes : track.activeNotes)
        for (const auto count : channelNotes)
            if (count > 0)
                return true;
    for (const auto held : track.sustainPedal)
        if (held)
            return true;
    return false;
}

juce::var MixEngine::schedulerState() const
{
    auto* info = new juce::DynamicObject();
    info->setProperty("performanceCores", (int) performanceCores.size());
    info->setProperty("helperCores", (int) helperCores.size());
    if (measureSchedule)
    {
        auto read = [](const RenderStats& stats)
        {
            auto* result = new juce::DynamicObject();
            juce::Array<juce::var> starts;
            for (const auto& count : stats.starts)
                starts.add((juce::int64) count.load(std::memory_order_relaxed));
            result->setProperty("starts", starts);
            result->setProperty("blocks", (juce::int64) stats.blocks.load());
            result->setProperty("late", (juce::int64) stats.late.load());
            result->setProperty("totalUs", (juce::int64) stats.totalUs.load());
            return juce::var(result);
        };
        info->setProperty("live", read(liveStats));
        info->setProperty("bounce", read(bounceStats));
    }
    return juce::var(info);
}

void MixEngine::finishRenderLoad(int64_t startTicks, int numSamples)
{
    const auto endTicks = juce::Time::getHighResolutionTicks();
    const auto ticksPerSecond = juce::Time::getHighResolutionTicksPerSecond();
    const auto elapsedUs = ticksPerSecond > 0
        ? (double) (endTicks - startTicks) * 1000000.0 / (double) ticksPerSecond
        : 0.0;
    const auto rate = actualSampleRate.load(std::memory_order_relaxed);
    const auto budget = rate > 0.0
        ? (double) numSamples * 1000000.0 / rate
        : 0.0;
    lastBudgetUs.store(budget, std::memory_order_release);

    if (budget <= 0.0)
    {
        smoothedRenderLoad.store(0.0, std::memory_order_release);
        return;
    }

    const auto blockLoad = elapsedUs / budget;
    if (measureSchedule && activeJob.isPlaying)
    {
        auto& stats = activeJob.enabledTracks ? bounceStats : liveStats;
        stats.blocks.fetch_add(1, std::memory_order_relaxed);
        stats.totalUs.fetch_add((uint64_t) elapsedUs, std::memory_order_relaxed);
        if (blockLoad > 1.0) stats.late.fetch_add(1, std::memory_order_relaxed);
    }
    const auto previous = smoothedRenderLoad.load(std::memory_order_acquire);
    smoothedRenderLoad.store(0.85 * previous + 0.15 * blockLoad,
                             std::memory_order_release);

    auto observedPeak = peakRenderLoadValue.load(std::memory_order_acquire);
    while (blockLoad > observedPeak
           && ! peakRenderLoadValue.compare_exchange_weak(
               observedPeak,
               blockLoad,
               std::memory_order_acq_rel,
               std::memory_order_acquire))
    {
    }
}

void MixEngine::processTrackStage(Track& track,
                                  int trackIndex,
                                  int64_t start,
                                  int numSamples,
                                  bool isPlaying)
{
    track.stageActive = false;
#if defined(_WIN64)
    if (measureSchedule && activeJob.isPlaying)
    {
        const auto cpu = GetCurrentProcessorNumber();
        auto& stats = activeJob.enabledTracks ? bounceStats : liveStats;
        if (cpu < stats.starts.size())
            stats.starts[cpu].fetch_add(1, std::memory_order_relaxed);
    }
#endif
    const auto renderStartTicks = juce::Time::getHighResolutionTicks();
    struct TrackRenderTimer
    {
        Track& track;
        int64_t startTicks;

        ~TrackRenderTimer()
        {
            const auto ticksPerSecond = juce::Time::getHighResolutionTicksPerSecond();
            const auto elapsedUs = ticksPerSecond > 0
                ? (double) (juce::Time::getHighResolutionTicks() - startTicks)
                    * 1000000.0 / (double) ticksPerSecond
                : 0.0;
            track.lastRenderUs.store(elapsedUs, std::memory_order_relaxed);
        }
    } trackTimer { track, renderStartTicks };
    juce::ignoreUnused(trackTimer);

    auto clearTrackOutput = [&track]()
    {
        if (track.buffer.getNumChannels() > 0)
            track.buffer.clear();
        track.peak.store(0.0f, std::memory_order_relaxed);
        track.lastBlockPeak = 0.0f;
    };

    if (track.dormant
        && track.plugin == nullptr
        && track.sf2 == nullptr
        && track.audio == nullptr)
    {
        clearTrackOutput();
        return;
    }

    if (activeJob.enabledTracks != nullptr
        && (trackIndex < 0
            || trackIndex >= (int) activeJob.enabledTracks->size()
            || (*activeJob.enabledTracks)[(size_t) trackIndex] == 0))
    {
        clearTrackOutput();
        return;
    }

    SourceInFlightGuard sourceGuard(track);
    if (! sourceGuard.isSafe())
    {
        clearTrackOutput();
        return;
    }

    const auto muted = track.mute.load(std::memory_order_acquire);
    const auto editorOpen = track.editorOpen.load(std::memory_order_acquire);
    if (isPlaying || editorOpen || track.lastBlockPeak >= 1.0e-6f)
        track.silentBlocks = 0;

    auto releasePending = false;
    bool midiHasEvents = false;
    {
        // Leave pending set if the control thread is editing; retry next block.
        const juce::SpinLock::ScopedTryLockType eventLock(track.eventsLock);
        if (! eventLock.isLocked())
        {
            clearTrackOutput();
            return;
        }

        track.midi.clear();
        releasePending = track.pendingAllNotesOff.exchange(false, std::memory_order_acq_rel);
        if (releasePending)
        {
            if (track.plugin != nullptr)
            {
                for (int ch = 0; ch < 16; ++ch)
                {
                    for (int note = 0; note < 128; ++note)
                    {
                        if (track.activeNotes[(size_t) ch][(size_t) note] > 0)
                        {
                            track.midi.addEvent(juce::MidiMessage::noteOff(ch + 1, note), 0);
                            track.activeNotes[(size_t) ch][(size_t) note] = 0;
                        }
                    }
                }

                for (int ch = 0; ch < 16; ++ch)
                {
                    if (track.sustainPedal[(size_t) ch])
                    {
                        track.midi.addEvent(juce::MidiMessage::controllerEvent(ch + 1, 64, 0), 0);
                        track.sustainPedal[(size_t) ch] = false;
                    }
                }

                track.midi.addEvent(juce::MidiMessage::allNotesOff(1), 0);
            }

            if (track.sf2 != nullptr)
                track.sf2->allNotesOff();

            for (auto& channelNotes : track.activeNotes)
                channelNotes.fill(0);
            track.sustainPedal.fill(false);
            track.silentBlocks = 0;
        }

        if (! muted && isPlaying && playing.load(std::memory_order_acquire))
        {
            const auto blockEnd = start + numSamples;
            while (track.eventCursor < track.events.size()
                   && track.events[track.eventCursor].sample < blockEnd)
            {
                const auto& event = track.events[track.eventCursor];
                const auto offset = (int) juce::jlimit<int64_t>(
                    (int64_t) 0,
                    (int64_t) juce::jmax(0, numSamples - 1),
                    event.sample - start);
                const auto& message = event.message;
                const auto channel = juce::jlimit(0, 15, message.getChannel() - 1);

                if (message.isNoteOn())
                {
                    const auto note = juce::jlimit(0, 127, message.getNoteNumber());
                    auto& count = track.activeNotes[(size_t) channel][(size_t) note];
                    if (count < 255)
                        ++count;
                }
                else if (message.isNoteOff())
                {
                    const auto note = juce::jlimit(0, 127, message.getNoteNumber());
                    auto& count = track.activeNotes[(size_t) channel][(size_t) note];
                    if (count > 0)
                        --count;
                }

                if (message.isControllerOfType(64))
                    track.sustainPedal[(size_t) channel] =
                        message.getControllerValue() >= 64;

                track.midi.addEvent(message, offset);
                ++track.eventCursor;
            }
        }

        midiHasEvents = ! track.midi.isEmpty();
    }

    const auto pendingNow =
        track.pendingAllNotesOff.load(std::memory_order_acquire);
    const auto hasActive = hasActiveNotesOrPedal(track);
    if (isPlaying || editorOpen || midiHasEvents || releasePending || pendingNow)
        track.silentBlocks = 0;

    if (! isPlaying
        && ! editorOpen
        && ! pendingNow
        && ! releasePending
        && ! midiHasEvents
        && ! hasActive
        && track.silentBlocks >= 64)
    {
        clearTrackOutput();
        return;
    }

    if ((track.plugin == nullptr
         && track.sf2 == nullptr
         && track.audio == nullptr)
        || (track.plugin == nullptr && ! isPlaying))
    {
        clearTrackOutput();
        return;
    }

    // Muted VSTs are only advanced when a panic/release must be delivered.
    if (muted && ! releasePending)
    {
        clearTrackOutput();
        track.silentBlocks = 0;
        return;
    }

    if (track.buffer.getNumChannels() < 2
        || track.buffer.getNumSamples() < numSamples)
    {
        clearTrackOutput();
        return;
    }

    track.buffer.clear();

    if (track.audio != nullptr)
    {
        const auto* asset = track.audio.get();
        const auto assetChannels = asset->getNumChannels();
        const auto assetSamples = asset->getNumSamples();
        auto* left = track.buffer.getWritePointer(0);
        auto* right = track.buffer.getWritePointer(1);
        for (int i = 0; i < numSamples; ++i)
        {
            const auto sourceIndex = start + i;
            if (sourceIndex < 0 || sourceIndex >= assetSamples)
                continue;
            const auto l = asset->getSample(0, (int) sourceIndex);
            left[i] = l;
            right[i] = assetChannels > 1
                ? asset->getSample(1, (int) sourceIndex)
                : l;
        }
    }
    else if (track.sf2 != nullptr)
    {
        auto* left = track.buffer.getWritePointer(0);
        auto* right = track.buffer.getWritePointer(1);
        int cursor = 0;
        for (const auto metadata : track.midi)
        {
            const auto offset = juce::jlimit(0, numSamples, metadata.samplePosition);
            if (offset > cursor)
            {
                track.sf2->render(left + cursor, right + cursor, offset - cursor);
                cursor = offset;
            }
            const auto message = metadata.getMessage();
            if (message.isNoteOn())
                track.sf2->noteOn(message.getNoteNumber(), message.getFloatVelocity());
            else if (message.isNoteOff())
                track.sf2->noteOff(message.getNoteNumber());
            else if (message.isController())
            {
                sf2ControlChangeCount.fetch_add(1, std::memory_order_relaxed);
                track.sf2->controlChange(message.getControllerNumber(),
                                          message.getControllerValue());
            }
            else if (message.isPitchWheel())
            {
                sf2PitchBendCount.fetch_add(1, std::memory_order_relaxed);
                track.sf2->pitchBend(message.getPitchWheelValue());
            }
        }
        if (cursor < numSamples)
            track.sf2->render(left + cursor, right + cursor, numSamples - cursor);
    }
    else if (! track.plugin->isSuspended())
    {
        track.plugin->processBlock(track.buffer, track.midi);
    }

    if (muted)
    {
        clearTrackOutput();
        track.silentBlocks = 0;
        return;
    }

    const juce::AudioBuffer<float>* audibleBuffer = &track.buffer;
    bool hasEnabledEffect = false;
    for (const auto& effect : track.effects)
        if (effect != nullptr
            && (effect->plugin != nullptr || effect->builtin != nullptr)
            && ! effect->bypass.load())
        {
            hasEnabledEffect = true;
            break;
        }

    if (hasEnabledEffect
        && track.effectsScratch.getNumChannels() >= 2
        && track.effectsScratch.getNumSamples() >= numSamples)
    {
        track.effectsScratch.clear();
        for (int channel = 0; channel < 2; ++channel)
        {
            const auto sourceChannel =
                juce::jmin(channel, track.buffer.getNumChannels() - 1);
            track.effectsScratch.copyFrom(channel,
                                          0,
                                          track.buffer,
                                          sourceChannel,
                                          0,
                                          numSamples);
        }
        processEffects(track.effects, track.effectsScratch);
        audibleBuffer = &track.effectsScratch;
    }

    float peak = 0.0f;
    for (int channel = 0; channel < audibleBuffer->getNumChannels(); ++channel)
        peak = juce::jmax(peak, audibleBuffer->getMagnitude(channel, 0, numSamples));
    if (peak > track.peak.load(std::memory_order_relaxed))
        track.peak.store(peak, std::memory_order_relaxed);

    auto mixed = false;
    {
        const juce::SpinLock::ScopedTryLockType mixGuard(track.mixLock);
        if (mixGuard.isLocked())
        {
            const auto baseGain = track.gain.load(std::memory_order_relaxed);
            const auto basePan = track.pan.load(std::memory_order_relaxed);
            const auto sourceChannels = audibleBuffer->getNumChannels();
            const auto* sourceLeft = audibleBuffer->getReadPointer(0);
            const auto* sourceRight = audibleBuffer->getReadPointer(
                sourceChannels > 1 ? 1 : 0);
            auto* outputLeft = track.buffer.getWritePointer(0);
            auto* outputRight = track.buffer.getWritePointer(1);

            for (int i = 0; i < numSamples; ++i)
            {
                const auto sample = start + i;
                const auto volume = baseGain
                                  * evalCurve(track.automation.volume, sample, 1.0f)
                                  * track.folderGain
                                  * evalCurve(track.folderAutomation, sample, 1.0f);
                const auto pan = juce::jlimit(
                    -1.0f,
                    1.0f,
                    evalCurve(track.automation.pan, sample, basePan));
                const auto leftPan = juce::jlimit(0.0f, 1.0f, 1.0f - pan);
                const auto rightPan = juce::jlimit(0.0f, 1.0f, 1.0f + pan);
                outputLeft[i] = sourceLeft[i] * volume * leftPan;
                outputRight[i] = sourceRight[i] * volume * rightPan;
            }
            mixed = true;
        }
    }

    track.lastBlockPeak = peak;
    if (! mixed)
    {
        track.silentBlocks = 0;
        return;
    }

    const auto peakIsSilent = peak < 1.0e-6f;
    if (peakIsSilent
        && ! isPlaying
        && ! editorOpen
        && track.midi.isEmpty()
        && ! releasePending
        && ! pendingNow
        && ! hasActiveNotesOrPedal(track)
        && track.silentBlocks < 128)
    {
        ++track.silentBlocks;
    }
    else
    {
        track.silentBlocks = 0;
    }

    track.stageActive = true;
}

void MixEngine::renderBlock(juce::AudioBuffer<float>& buffer, int numSamples)
{
    juce::ScopedNoDenormals noDenormals;
    renderBlockInternal(buffer, numSamples, nullptr);
}

void MixEngine::renderBlockInternal(
    juce::AudioBuffer<float>& buffer,
    int numSamples,
    const std::vector<uint8_t>* enabledTracks)
{
    const auto renderStartTicks = juce::Time::getHighResolutionTicks();
    const AudioCallbackGuard callbackGuard(*this);
    juce::ScopedNoDenormals noDenormals;
    buffer.clear();
    const auto snapshot = currentSnapshot();
    const auto isPlaying = playing.load(std::memory_order_acquire);
    const auto start = isPlaying ? playhead.load(std::memory_order_acquire) : 0;
    const ScopedRenderCore liveCore(enabledTracks == nullptr && isPlaying && ! performanceCores.empty()
                                    ? performanceCores.front() : 0);

    auto updateMeters = [this, &buffer, numSamples]()
    {
        const auto meterSampleRate = actualSampleRate.load(std::memory_order_relaxed) > 0.0
                                   ? actualSampleRate.load(std::memory_order_relaxed)
                                   : cfg.sampleRate;
        const auto meterDecay = (float) std::exp(
            -(double) numSamples / juce::jmax(1.0, meterSampleRate * 0.08));
        const auto blockPeakL = buffer.getNumChannels() > 0
                              ? buffer.getMagnitude(0, 0, numSamples)
                              : 0.0f;
        const auto blockPeakR = buffer.getNumChannels() > 1
                              ? buffer.getMagnitude(1, 0, numSamples)
                              : blockPeakL;
        masterMeterL.store(juce::jmax(blockPeakL, masterMeterL.load() * meterDecay));
        masterMeterR.store(juce::jmax(blockPeakR, masterMeterR.load() * meterDecay));

        float peak = 0.0f;
        for (int channel = 0; channel < buffer.getNumChannels(); ++channel)
            peak = juce::jmax(peak, buffer.getMagnitude(channel, 0, numSamples));
        if (peak > masterPeakValue.load())
            masterPeakValue = peak;
    };

    if (snapshot == nullptr)
    {
        finishRenderLoad(renderStartTicks, numSamples);
        return;
    }

    for (auto& bus : snapshot->buses)
        if (bus != nullptr && bus->buffer.getNumSamples() >= numSamples)
            bus->buffer.clear();

    activeJob.snapshot = snapshot.get();
    activeJob.enabledTracks = enabledTracks;
    activeJob.start = start;
    activeJob.numSamples = numSamples;
    activeJob.isPlaying = isPlaying;
    activeJob.totalTracks = (int) snapshot->tracks.size();
    // Bounded, allocation-free scheduling. Only reorder independent work,
    // never the track graph or deterministic accumulation below.
    activeJob.ordered = ! performanceCores.empty() && isPlaying
        && snapshot->tracks.size() > performanceCores.size()
        && snapshot->tracks.size() <= activeJob.order.size();
    bool useHelpers = false;
    if (activeJob.ordered)
    {
        std::array<double, 256> cost;
        for (int i = 0; i < activeJob.totalTracks; ++i)
        {
            const auto& track = snapshot->tracks[(size_t) i];
            cost[(size_t) i] = track ? track->lastRenderUs.load(std::memory_order_relaxed) : 0.0;
            activeJob.order[(size_t) i] = i;
        }
        std::sort(activeJob.order.begin(), activeJob.order.begin() + activeJob.totalTracks,
                  [&cost](int a, int b) { return cost[(size_t) a] > cost[(size_t) b]; });
        // Don't contend for SMT resources just because a project contains
        // additional silent or inexpensive tracks. Start with physical cores.
        const auto overflowUs = cost[(size_t) activeJob.order[performanceCores.size()]];
        useHelpers = ! helperCores.empty() && overflowUs >= 100.0
            && overflowUs >= 0.2 * cost[(size_t) activeJob.order[0]];
    }

    const auto workerCount = (int) renderWorkers.size();
    if (snapshot->tracks.size() >= 2
        && snapshot->tracks.size() <= 65535
        && workerCount > 0)
    {
        workerRealtime.store(isPlaying && enabledTracks == nullptr, std::memory_order_relaxed);
        const auto expectedGeneration =
            jobGeneration.load(std::memory_order_relaxed) + 1;
        const auto totalTracks = (int) snapshot->tracks.size();
        jobNextTrackIndex.store(
            ((uint64_t) (uint32_t) expectedGeneration << 32)
                | ((uint64_t) (uint16_t) totalTracks << 16),
            std::memory_order_release);
        jobRemaining.store(totalTracks,
                           std::memory_order_release);
        const auto generation =
            jobGeneration.fetch_add(1, std::memory_order_acq_rel) + 1;
        jassert(generation == expectedGeneration);
        renderWorkerCv.notify_all();
        if (useHelpers)
        {
            helperGeneration.store(generation, std::memory_order_release);
            helperCv.notify_all();
        }

        consumeRenderJob(generation);
        while (jobRemaining.load(std::memory_order_acquire) != 0)
            std::this_thread::yield();
    }
    else
    {
        for (int i = 0; i < activeJob.totalTracks; ++i)
        {
            auto& track = snapshot->tracks[(size_t) i];
            if (track != nullptr)
            {
                try
                {
                    processTrackStage(*track, i, start, numSamples, isPlaying);
                }
                catch (...)
                {
                    track->stageActive = false;
                    if (track->buffer.getNumChannels() > 0)
                        track->buffer.clear();
                    track->peak.store(0.0f, std::memory_order_relaxed);
                    static std::atomic<int> fallbackErrLogs { 0 };
                    if (fallbackErrLogs.fetch_add(1, std::memory_order_relaxed) < 16)
                        std::cerr << "[tsov-host] processTrackStage exception (serial) track="
                                  << i << " name=" << track->name << std::endl;
                }
            }
        }
    }

    // Stage 2: deterministic audio-thread-only accumulation.
    for (const auto& trackPtr : snapshot->tracks)
    {
        if (trackPtr == nullptr
            || ! trackPtr->stageActive
            || trackPtr->mute.load(std::memory_order_acquire))
            continue;

        const auto& track = *trackPtr;
        if (track.targetBusIndex >= 0
            && track.targetBusIndex < (int) snapshot->buses.size())
        {
            auto& target = *snapshot->buses[(size_t) track.targetBusIndex];
            if (target.buffer.getNumChannels() >= 2
                && target.buffer.getNumSamples() >= numSamples)
            {
                target.buffer.addFrom(0, 0, track.buffer, 0, 0, numSamples);
                target.buffer.addFrom(1, 0, track.buffer, 1, 0, numSamples);
            }
        }
        else
        {
            if (buffer.getNumChannels() > 0)
                buffer.addFrom(0, 0, track.buffer, 0, 0, numSamples);
            if (buffer.getNumChannels() > 1)
                buffer.addFrom(1, 0, track.buffer, 1, 0, numSamples);
        }

        for (const auto& send : track.sends)
        {
            if (send.amount <= 0.0f)
                continue;
            if (send.busIndex >= 0
                && send.busIndex < (int) snapshot->buses.size())
            {
                auto& target = *snapshot->buses[(size_t) send.busIndex];
                if (target.buffer.getNumChannels() >= 2
                    && target.buffer.getNumSamples() >= numSamples)
                {
                    target.buffer.addFrom(0, 0, track.buffer, 0, 0,
                                          numSamples, send.amount);
                    target.buffer.addFrom(1, 0, track.buffer, 1, 0,
                                          numSamples, send.amount);
                }
            }
            else
            {
                if (buffer.getNumChannels() > 0)
                    buffer.addFrom(0, 0, track.buffer, 0, 0,
                                   numSamples, send.amount);
                if (buffer.getNumChannels() > 1)
                    buffer.addFrom(1, 0, track.buffer, 1, 0,
                                   numSamples, send.amount);
            }
        }
    }

    // Stage 3: buses -> master, then master effects/gain, remain serial.
    for (auto& bus : snapshot->buses)
    {
        if (bus == nullptr)
            continue;
        if (bus->mute.load())
            continue;
        if (bus->buffer.getNumChannels() < 2
            || bus->buffer.getNumSamples() < numSamples
            || bus->effectsScratch.getNumChannels() < 2
            || bus->effectsScratch.getNumSamples() < numSamples)
            continue;

        bool hasEnabledEffect = false;
        for (const auto& effect : bus->effects)
            if (effect != nullptr
                && (effect->plugin != nullptr || effect->builtin != nullptr)
                && ! effect->bypass.load())
            {
                hasEnabledEffect = true;
                break;
            }

        if (hasEnabledEffect)
        {
            bus->effectsScratch.clear();
            for (int channel = 0; channel < 2; ++channel)
                bus->effectsScratch.copyFrom(channel, 0, bus->buffer,
                                             channel, 0, numSamples);
            processEffects(bus->effects, bus->effectsScratch);
            for (int channel = 0; channel < 2; ++channel)
                bus->buffer.copyFrom(channel, 0, bus->effectsScratch,
                                     channel, 0, numSamples);
        }

        const juce::SpinLock::ScopedTryLockType mixGuard(bus->mixLock);
        if (! mixGuard.isLocked())
            continue;

        const auto baseGain = bus->gain.load();
        const auto basePan = bus->pan.load();
        const auto* left = bus->buffer.getReadPointer(0);
        const auto* right = bus->buffer.getReadPointer(1);
        for (int i = 0; i < numSamples; ++i)
        {
            const auto sample = start + i;
            const auto volume =
                baseGain * evalCurve(bus->automation.volume, sample, 1.0f);
            const auto pan = juce::jlimit(
                -1.0f,
                1.0f,
                evalCurve(bus->automation.pan, sample, basePan));
            const auto leftPan = juce::jlimit(0.0f, 1.0f, 1.0f - pan);
            const auto rightPan = juce::jlimit(0.0f, 1.0f, 1.0f + pan);
            if (buffer.getNumChannels() > 0)
                buffer.addSample(0, i, left[i] * volume * leftPan);
            if (buffer.getNumChannels() > 1)
                buffer.addSample(1, i, right[i] * volume * rightPan);
        }
    }

    if (! snapshot->masterEffects.empty())
    {
        bool hasEnabledEffect = false;
        for (const auto& effect : snapshot->masterEffects)
            if (effect != nullptr
                && (effect->plugin != nullptr || effect->builtin != nullptr)
                && ! effect->bypass.load())
            {
                hasEnabledEffect = true;
                break;
            }

        if (hasEnabledEffect)
            processEffects(snapshot->masterEffects, buffer);
    }

    {
        const juce::SpinLock::ScopedTryLockType mixGuard(masterMixLock);
        const MixAutomation* automation =
            mixGuard.isLocked() ? &masterAutomation : nullptr;
        const auto baseGain = (float) cfg.masterGain * masterGain.load();
        const auto basePan = masterPan.load();
        auto* left =
            buffer.getNumChannels() > 0 ? buffer.getWritePointer(0) : nullptr;
        auto* right =
            buffer.getNumChannels() > 1 ? buffer.getWritePointer(1) : nullptr;
        for (int i = 0; i < numSamples; ++i)
        {
            const auto sample = start + i;
            const auto volume = baseGain * (automation != nullptr
                                          ? evalCurve(automation->volume,
                                                      sample,
                                                      1.0f)
                                          : 1.0f);
            const auto pan = juce::jlimit(
                -1.0f,
                1.0f,
                automation != nullptr
                    ? evalCurve(automation->pan, sample, basePan)
                    : basePan);
            const auto leftPan = juce::jlimit(0.0f, 1.0f, 1.0f - pan);
            const auto rightPan = juce::jlimit(0.0f, 1.0f, 1.0f + pan);
            if (left != nullptr)
                left[i] *= volume * leftPan;
            if (right != nullptr)
                right[i] *= volume * rightPan;
        }
    }

    mixMetronome(buffer, numSamples, isPlaying);
    updateMeters();
    finishRenderLoad(renderStartTicks, numSamples);
}

juce::String MixEngine::deviceName() const
{
    if (auto* device = deviceManager.getCurrentAudioDevice())
        return device->getName();
    return {};
}

juce::String MixEngine::deviceTypeName() const
{
    if (auto* device = deviceManager.getCurrentAudioDevice())
        return device->getTypeName();
    return {};
}

int MixEngine::xrunCount() const
{
    return deviceManager.getXRunCount();
}

int MixEngine::outputLatencySamples() const
{
    if (auto* device = deviceManager.getCurrentAudioDevice())
        return device->getOutputLatencyInSamples();
    return 0;
}

juce::Array<double> MixEngine::availableSampleRates() const
{
    if (auto* device = deviceManager.getCurrentAudioDevice())
        return device->getAvailableSampleRates();
    return {};
}

juce::Array<int> MixEngine::availableBufferSizes() const
{
    if (auto* device = deviceManager.getCurrentAudioDevice())
        return device->getAvailableBufferSizes();
    return {};
}
} // namespace tsov
