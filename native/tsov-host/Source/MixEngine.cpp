#include "MixEngine.h"

#include <algorithm>
#include <cmath>
#include <iostream>

namespace
{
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
} // namespace

namespace tsov
{
MixEngine::~MixEngine()
{
    close();
}

bool MixEngine::open(const Config& config, juce::String& error)
{
    cfg = config;
    return openDevice(error);
}

bool MixEngine::openDevice(juce::String& error)
{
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
        if (type != nullptr && cfg.deviceSubstring.isNotEmpty())
        {
            type->scanForDevices();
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
    releaseDevice();
    releaseTracks();
}

void MixEngine::releaseTracks()
{
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    for (auto& track : tracks)
    {
        if (track->plugin != nullptr)
            track->plugin->releaseResources();
        for (auto& effect : track->effects)
        {
            if (effect->plugin != nullptr)
                effect->plugin->releaseResources();
            if (effect->builtin != nullptr)
                effect->builtin->reset();
        }
    }
    for (auto& bus : buses)
    {
        for (auto& effect : bus->effects)
        {
            if (effect->plugin != nullptr)
                effect->plugin->releaseResources();
            if (effect->builtin != nullptr)
                effect->builtin->reset();
        }
    }
    for (auto& effect : masterEffects)
    {
        if (effect->plugin != nullptr)
            effect->plugin->releaseResources();
        if (effect->builtin != nullptr)
            effect->builtin->reset();
    }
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

    auto track = std::make_unique<Track>();
    track->name = name.isEmpty() ? instance->getName() : name;
    track->plugin = std::move(instance);
    track->gain = gain;
    track->pan = juce::jlimit(-1.0f, 1.0f, pan);
    track->testPattern = testPattern;
    track->noteOffset = noteOffset;
    track->midi.ensureSize(midiCapacityFor(0));

    const auto sampleRateNow = actualSampleRate.load();
    const auto blockSizeNow = actualBlockSize.load();
    if (sampleRateNow > 0.0 && blockSizeNow > 0)
    {
        track->plugin->prepareToPlay(sampleRateNow, blockSizeNow);
        track->buffer.setSize(juce::jmax(2, track->plugin->getTotalNumOutputChannels()), blockSizeNow);
        if (track->testPattern)
            buildTestPattern(*track, sampleRateNow);
    }

    preparedSampleRate = 0.0;
    preparedBlockSize = 0;
    tracks.push_back(std::move(track));
    return (int) tracks.size() - 1;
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

    auto track = std::make_unique<Track>();
    track->name = name.isEmpty() ? juce::String("SF2") : name;
    track->sf2 = std::move(synth);
    track->gain = gain;
    track->pan = juce::jlimit(-1.0f, 1.0f, pan);
    track->testPattern = testPattern;
    track->noteOffset = noteOffset;
    track->buffer.setSize(2, 512);
    track->midi.ensureSize(midiCapacityFor(0));

    const auto sampleRateNow = actualSampleRate.load();
    const auto blockSizeNow = actualBlockSize.load();
    if (sampleRateNow > 0.0 && blockSizeNow > 0)
    {
        juce::String error;
        if (! track->sf2->prepare(sampleRateNow, error))
            std::cerr << "SF2 prepare failed: " << error << std::endl;
        track->buffer.setSize(2, blockSizeNow);
        if (track->testPattern)
            buildTestPattern(*track, sampleRateNow);
    }

    preparedSampleRate = 0.0;
    preparedBlockSize = 0;
    tracks.push_back(std::move(track));
    return (int) tracks.size() - 1;
}

int MixEngine::addAudioTrack(std::unique_ptr<juce::AudioBuffer<float>> audio,
                             const juce::String& name,
                             float gain,
                             float pan)
{
    if (audio == nullptr || audio->getNumSamples() <= 0)
        return -1;

    auto track = std::make_unique<Track>();
    track->name = name.isEmpty() ? juce::String("Audio") : name;
    track->audio = std::move(audio);
    track->gain = gain;
    track->pan = juce::jlimit(-1.0f, 1.0f, pan);
    track->buffer.setSize(2, 512);
    track->midi.ensureSize(midiCapacityFor(0));
    preparedSampleRate = 0.0;
    preparedBlockSize = 0;
    tracks.push_back(std::move(track));
    return (int) tracks.size() - 1;
}

void MixEngine::clearTracks()
{
    releaseTracks();
    {
        const juce::CriticalSection::ScopedLockType lock(effectsLock);
        tracks.clear();
        masterEffects.clear();
        masterFxScratch.setSize(0, 0);
        preparedSampleRate = 0.0;
        preparedBlockSize = 0;
    }
}

MixTrackInfo MixEngine::trackInfo(int index) const
{
    MixTrackInfo info;
    if (index < 0 || index >= (int) tracks.size())
        return info;

    const auto& track = *tracks[(size_t) index];
    const juce::SpinLock::ScopedLockType lock(track.eventsLock);
    info.name = track.name;
    info.gain = track.gain;
    info.pan = track.pan;
    info.mute = track.mute;
    info.noteCount = (int) track.notes.size();
    return info;
}

float MixEngine::trackPeak(int index) const
{
    if (index < 0 || index >= (int) tracks.size())
        return 0.0f;
    return tracks[(size_t) index]->peak.load();
}

void MixEngine::setTrackGain(int index, float gain)
{
    if (index >= 0 && index < (int) tracks.size())
        tracks[(size_t) index]->gain.store(juce::jlimit(0.0f, 2.0f, gain));
}

void MixEngine::setTrackPan(int index, float pan)
{
    if (index >= 0 && index < (int) tracks.size())
        tracks[(size_t) index]->pan.store(juce::jlimit(-1.0f, 1.0f, pan));
}

void MixEngine::setTrackMute(int index, bool mute)
{
    if (index >= 0 && index < (int) tracks.size())
        tracks[(size_t) index]->mute.store(mute);
}

void MixEngine::setNotes(int index,
                         std::vector<MixNote> notes,
                         std::vector<MixPerfEvent> perfEvents)
{
    if (index < 0 || index >= (int) tracks.size())
        return;

    auto& track = *tracks[(size_t) index];
    const juce::SpinLock::ScopedLockType lock(track.eventsLock);
    track.notes = std::move(notes);
    /* P86d：真实谱面到达后必须关掉 testPattern——否则设备重开（stop→release_device→play）
       时 prepareTracks 会拿 32 个「每秒一声」的测试音把谱面覆盖掉，听感就是「一直在放测试音频」。 */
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
    const auto target = playhead.load();
    track.eventCursor = (size_t) std::distance(
        track.events.begin(),
        std::lower_bound(track.events.begin(), track.events.end(), target,
                         [](const MixTimedEvent& event, int64_t value)
                         {
                             return event.sample < value;
                         }));
}

MixEngine::MixTrackMixInfo MixEngine::trackMixInfo(int index) const
{
    MixTrackMixInfo info;
    if (index < 0 || index >= (int) tracks.size())
        return info;

    const auto& track = *tracks[(size_t) index];
    const juce::SpinLock::ScopedLockType mixGuard(track.mixLock);
    info.busName = track.busName;
    info.sends = track.sends;
    info.automation = track.automation;
    info.folderGain = track.folderGain;
    info.folderAutomation = track.folderAutomation;
    return info;
}

void MixEngine::resolveTrackRouting(Track& track)
{
    track.targetBusIndex = -1;
    if (track.busName.isNotEmpty() && track.busName != "master")
    {
        for (int i = 0; i < (int) buses.size(); ++i)
            if (buses[(size_t) i]->name == track.busName)
            {
                track.targetBusIndex = i;
                break;
            }
    }

    for (auto& send : track.sends)
    {
        send.busIndex = -1;
        if (send.busName.isEmpty() || send.busName == "master")
            continue;
        for (int i = 0; i < (int) buses.size(); ++i)
            if (buses[(size_t) i]->name == send.busName)
            {
                send.busIndex = i;
                break;
            }
    }
}

int MixEngine::addBus(const juce::String& name, float gain, float pan, bool mute)
{
    const auto trimmed = name.trim();
    if (trimmed.isEmpty() || trimmed == "master")
        return -1;

    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    for (const auto& existing : buses)
        if (existing->name == trimmed)
            return -1;

    auto bus = std::make_unique<Bus>();
    bus->name = trimmed;
    bus->gain = juce::jlimit(0.0f, 2.0f, gain);
    bus->pan = juce::jlimit(-1.0f, 1.0f, pan);
    bus->mute = mute;
    const auto blockSizeNow = actualBlockSize.load();
    if (blockSizeNow > 0)
    {
        bus->buffer.setSize(2, blockSizeNow);
        bus->effectsScratch.setSize(2, blockSizeNow);
    }
    buses.push_back(std::move(bus));
    const auto index = (int) buses.size() - 1;

    for (auto& track : tracks)
    {
        const juce::SpinLock::ScopedLockType mixGuard(track->mixLock);
        resolveTrackRouting(*track);
    }
    return index;
}

void MixEngine::clearBuses()
{
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    for (auto& bus : buses)
    {
        for (auto& effect : bus->effects)
        {
            if (effect->plugin != nullptr)
                effect->plugin->releaseResources();
            if (effect->builtin != nullptr)
                effect->builtin->reset();
        }
    }
    buses.clear();
    for (auto& track : tracks)
    {
        const juce::SpinLock::ScopedLockType mixGuard(track->mixLock);
        resolveTrackRouting(*track);
    }
}

juce::String MixEngine::busName(int busIndex) const
{
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    if (busIndex < 0 || busIndex >= (int) buses.size())
        return {};
    return buses[(size_t) busIndex]->name;
}

int MixEngine::busIndexForName(const juce::String& name) const
{
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    for (int i = 0; i < (int) buses.size(); ++i)
        if (buses[(size_t) i]->name == name)
            return i;
    return -1;
}

MixEngine::MixBusInfo MixEngine::busInfo(int busIndex) const
{
    MixBusInfo info;
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    if (busIndex < 0 || busIndex >= (int) buses.size())
        return info;
    const auto& bus = *buses[(size_t) busIndex];
    const juce::SpinLock::ScopedLockType mixGuard(bus.mixLock);
    info.name = bus.name;
    info.gain = bus.gain.load();
    info.pan = bus.pan.load();
    info.mute = bus.mute.load();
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
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    if (trackIndex < 0 || trackIndex >= (int) tracks.size())
        return;

    for (auto& send : newSends)
        send.amount = juce::jlimit(0.0f, 2.0f, send.amount);

    auto& track = *tracks[(size_t) trackIndex];
    const juce::SpinLock::ScopedLockType mixGuard(track.mixLock);
    track.busName = newBusName.isEmpty() ? juce::String("master") : newBusName;
    track.sends = std::move(newSends);
    resolveTrackRouting(track);
}

void MixEngine::setTrackAutomation(int trackIndex,
                                   MixAutomation autoData,
                                   float newFolderGain,
                                   std::vector<MixCurvePoint> folderAuto)
{
    if (trackIndex < 0 || trackIndex >= (int) tracks.size())
        return;

    auto& track = *tracks[(size_t) trackIndex];
    const juce::SpinLock::ScopedLockType mixGuard(track.mixLock);
    track.automation = std::move(autoData);
    track.folderGain = juce::jlimit(0.0f, 2.0f, newFolderGain);
    track.folderAutomation = std::move(folderAuto);
}

void MixEngine::setBusMix(const juce::String& name,
                          float gain,
                          float pan,
                          bool mute,
                          const MixAutomation* autoData)
{
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    Bus* target = nullptr;
    for (auto& bus : buses)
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

    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    if (trackIndex < 0 || trackIndex >= (int) tracks.size())
        return false;

    const auto sampleRateNow = actualSampleRate.load();
    const auto blockSizeNow = actualBlockSize.load();
    if (sampleRateNow > 0.0 && blockSizeNow > 0)
    {
        plugin->prepareToPlay(sampleRateNow, blockSizeNow);
        tracks[(size_t) trackIndex]->effectsScratch.setSize(2, blockSizeNow);
    }

    auto slot = std::make_unique<EffectSlot>();
    slot->name = name.isEmpty() ? plugin->getName() : name;
    slot->pluginPath = pluginPath;
    slot->plugin = std::move(plugin);
    slot->bypass = bypass;
    tracks[(size_t) trackIndex]->effects.push_back(std::move(slot));
    return true;
}

bool MixEngine::addMasterEffect(std::unique_ptr<juce::AudioPluginInstance> plugin,
                                const juce::String& name,
                                const juce::String& pluginPath,
                                bool bypass)
{
    if (plugin == nullptr)
        return false;

    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    const auto sampleRateNow = actualSampleRate.load();
    const auto blockSizeNow = actualBlockSize.load();
    if (sampleRateNow > 0.0 && blockSizeNow > 0)
    {
        plugin->prepareToPlay(sampleRateNow, blockSizeNow);
        masterFxScratch.setSize(2, blockSizeNow);
    }

    auto slot = std::make_unique<EffectSlot>();
    slot->name = name.isEmpty() ? plugin->getName() : name;
    slot->pluginPath = pluginPath;
    slot->plugin = std::move(plugin);
    slot->bypass = bypass;
    masterEffects.push_back(std::move(slot));
    return true;
}

bool MixEngine::addTrackBuiltinEffect(int trackIndex,
                                      std::unique_ptr<BuiltinEffect> builtin,
                                      const juce::String& name,
                                      bool bypass)
{
    if (builtin == nullptr)
        return false;

    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    if (trackIndex < 0 || trackIndex >= (int) tracks.size())
        return false;

    const auto sampleRateNow = actualSampleRate.load();
    const auto blockSizeNow = actualBlockSize.load();
    if (sampleRateNow > 0.0 && blockSizeNow > 0)
    {
        builtin->prepare(sampleRateNow, blockSizeNow);
        tracks[(size_t) trackIndex]->effectsScratch.setSize(2, blockSizeNow);
    }

    auto slot = std::make_unique<EffectSlot>();
    slot->name = name.isEmpty() ? builtin->getKind() : name;
    slot->pluginPath = builtin->getKind();
    slot->builtin = std::move(builtin);
    slot->bypass = bypass;
    tracks[(size_t) trackIndex]->effects.push_back(std::move(slot));
    return true;
}

bool MixEngine::addMasterBuiltinEffect(std::unique_ptr<BuiltinEffect> builtin,
                                       const juce::String& name,
                                       bool bypass)
{
    if (builtin == nullptr)
        return false;

    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    const auto sampleRateNow = actualSampleRate.load();
    const auto blockSizeNow = actualBlockSize.load();
    if (sampleRateNow > 0.0 && blockSizeNow > 0)
    {
        builtin->prepare(sampleRateNow, blockSizeNow);
        masterFxScratch.setSize(2, blockSizeNow);
    }

    auto slot = std::make_unique<EffectSlot>();
    slot->name = name.isEmpty() ? builtin->getKind() : name;
    slot->pluginPath = builtin->getKind();
    slot->builtin = std::move(builtin);
    slot->bypass = bypass;
    masterEffects.push_back(std::move(slot));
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

    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    if (busIndex < 0 || busIndex >= (int) buses.size())
        return false;

    const auto sampleRateNow = actualSampleRate.load();
    const auto blockSizeNow = actualBlockSize.load();
    if (sampleRateNow > 0.0 && blockSizeNow > 0)
    {
        plugin->prepareToPlay(sampleRateNow, blockSizeNow);
        buses[(size_t) busIndex]->effectsScratch.setSize(2, blockSizeNow);
    }

    auto slot = std::make_unique<EffectSlot>();
    slot->name = name.isEmpty() ? plugin->getName() : name;
    slot->pluginPath = pluginPath;
    slot->plugin = std::move(plugin);
    slot->bypass = bypass;
    buses[(size_t) busIndex]->effects.push_back(std::move(slot));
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

    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    if (busIndex < 0 || busIndex >= (int) buses.size())
        return false;

    const auto sampleRateNow = actualSampleRate.load();
    const auto blockSizeNow = actualBlockSize.load();
    if (sampleRateNow > 0.0 && blockSizeNow > 0)
    {
        builtin->prepare(sampleRateNow, blockSizeNow);
        buses[(size_t) busIndex]->effectsScratch.setSize(2, blockSizeNow);
    }

    auto slot = std::make_unique<EffectSlot>();
    slot->name = name.isEmpty() ? builtin->getKind() : name;
    slot->pluginPath = builtin->getKind();
    slot->builtin = std::move(builtin);
    slot->bypass = bypass;
    buses[(size_t) busIndex]->effects.push_back(std::move(slot));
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
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    EffectSlot* effect = nullptr;

    if (target == "effect")
    {
        if (trackIndex < 0 || trackIndex >= (int) tracks.size())
            return false;
        auto& effects = tracks[(size_t) trackIndex]->effects;
        if (fxIndex < 0 || fxIndex >= (int) effects.size())
            return false;
        effect = effects[(size_t) fxIndex].get();
    }
    else if (target == "master_effect")
    {
        if (fxIndex < 0 || fxIndex >= (int) masterEffects.size())
            return false;
        effect = masterEffects[(size_t) fxIndex].get();
    }
    else if (target == "bus_effect")
    {
        if (trackIndex < 0 || trackIndex >= (int) buses.size())
            return false;
        auto& effects = buses[(size_t) trackIndex]->effects;
        if (fxIndex < 0 || fxIndex >= (int) effects.size())
            return false;
        effect = effects[(size_t) fxIndex].get();
    }

    if (effect == nullptr || effect->builtin == nullptr)
        return false;

    if (! params.isVoid() && params.getDynamicObject() == nullptr)
    {
        error = "builtin effect params must be an object";
        return false;
    }

    effect->builtin->setParams(params);
    return true;
}

bool MixEngine::setEffectBypass(const juce::String& target,
                                int trackIndex,
                                int fxIndex,
                                bool bypass)
{
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    if (target == "effect")
    {
        if (trackIndex < 0 || trackIndex >= (int) tracks.size())
            return false;
        auto& effects = tracks[(size_t) trackIndex]->effects;
        if (fxIndex < 0 || fxIndex >= (int) effects.size())
            return false;
        effects[(size_t) fxIndex]->bypass = bypass;
        return true;
    }

    if (target == "master_effect")
    {
        if (fxIndex < 0 || fxIndex >= (int) masterEffects.size())
            return false;
        masterEffects[(size_t) fxIndex]->bypass = bypass;
        return true;
    }

    if (target == "bus_effect")
    {
        if (trackIndex < 0 || trackIndex >= (int) buses.size())
            return false;
        auto& effects = buses[(size_t) trackIndex]->effects;
        if (fxIndex < 0 || fxIndex >= (int) effects.size())
            return false;
        effects[(size_t) fxIndex]->bypass = bypass;
        return true;
    }

    return false;
}

juce::AudioPluginInstance* MixEngine::findPlugin(const juce::String& target,
                                                 int trackIndex,
                                                 int fxIndex,
                                                 juce::String* outName,
                                                 juce::String* outPath) const
{
    const juce::CriticalSection::ScopedLockType lock(effectsLock);

    if (target == "track")
    {
        if (trackIndex < 0 || trackIndex >= (int) tracks.size())
            return nullptr;
        auto& track = *tracks[(size_t) trackIndex];
        if (outName != nullptr)
            *outName = track.name;
        if (outPath != nullptr && track.plugin != nullptr)
            *outPath = track.plugin->getPluginDescription().fileOrIdentifier;
        return track.plugin.get();
    }

    if (target == "effect")
    {
        if (trackIndex < 0 || trackIndex >= (int) tracks.size())
            return nullptr;
        auto& effects = tracks[(size_t) trackIndex]->effects;
        if (fxIndex < 0 || fxIndex >= (int) effects.size())
            return nullptr;
        auto& effect = *effects[(size_t) fxIndex];
        if (outName != nullptr)
            *outName = effect.name;
        if (outPath != nullptr)
            *outPath = effect.pluginPath;
        return effect.plugin.get();
    }

    if (target == "master_effect")
    {
        if (fxIndex < 0 || fxIndex >= (int) masterEffects.size())
            return nullptr;
        auto& effect = *masterEffects[(size_t) fxIndex];
        if (outName != nullptr)
            *outName = effect.name;
        if (outPath != nullptr)
            *outPath = effect.pluginPath;
        return effect.plugin.get();
    }

    if (target == "bus_effect")
    {
        if (trackIndex < 0 || trackIndex >= (int) buses.size())
            return nullptr;
        auto& effects = buses[(size_t) trackIndex]->effects;
        if (fxIndex < 0 || fxIndex >= (int) effects.size())
            return nullptr;
        auto& effect = *effects[(size_t) fxIndex];
        if (outName != nullptr)
            *outName = effect.name;
        if (outPath != nullptr)
            *outPath = effect.pluginPath;
        return effect.plugin.get();
    }

    return nullptr;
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
    const juce::CriticalSection::ScopedLockType lock(effectsLock);
    for (auto& track : tracks)
    {
        if (track->audio != nullptr)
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
        track->effectsScratch.setSize(2, blockSize);
        for (auto& effect : track->effects)
        {
            if (effect->plugin != nullptr)
                effect->plugin->prepareToPlay(sampleRate, blockSize);
            if (effect->builtin != nullptr)
                effect->builtin->prepare(sampleRate, blockSize);
            effect->emptyMidi.clear();
        }
        track->buffer.clear();
        track->effectsScratch.clear();
        track->peak = 0.0f;
        track->eventCursor = 0;
        if (track->testPattern)
            buildTestPattern(*track, sampleRate);
    }

    masterFxScratch.setSize(2, blockSize);
    masterFxScratch.clear();
    for (auto& effect : masterEffects)
    {
        if (effect->plugin != nullptr)
            effect->plugin->prepareToPlay(sampleRate, blockSize);
        if (effect->builtin != nullptr)
            effect->builtin->prepare(sampleRate, blockSize);
        effect->emptyMidi.clear();
    }
    for (auto& bus : buses)
    {
        bus->buffer.setSize(2, blockSize);
        bus->effectsScratch.setSize(2, blockSize);
        bus->buffer.clear();
        bus->effectsScratch.clear();
        for (auto& effect : bus->effects)
        {
            if (effect->plugin != nullptr)
                effect->plugin->prepareToPlay(sampleRate, blockSize);
            if (effect->builtin != nullptr)
                effect->builtin->prepare(sampleRate, blockSize);
            effect->emptyMidi.clear();
        }
    }
    preparedSampleRate = sampleRate;
    preparedBlockSize = blockSize;
}

void MixEngine::play()
{
    playhead = 0;
    for (auto& track : tracks)
    {
        const juce::SpinLock::ScopedLockType lock(track->eventsLock);
        track->eventCursor = 0;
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
    for (auto& track : tracks)
    {
        const juce::SpinLock::ScopedLockType lock(track->eventsLock);
        track->eventCursor = (size_t) std::distance(
            track->events.begin(),
            std::lower_bound(track->events.begin(), track->events.end(), sample,
                             [](const MixTimedEvent& event, int64_t value)
                             {
                                 return event.sample < value;
                             }));
        track->pendingAllNotesOff.store(true);
        if (track->sf2 != nullptr)
            track->sf2->allNotesOff();
    }
}

void MixEngine::releaseActiveNotes()
{
    for (auto& track : tracks)
    {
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
        for (const auto& channelNotes : engine.tracks[0]->activeNotes)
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

        const auto& events = engine.tracks[0]->events;
        if (events.size() != 4
            || ! events[2].message.isNoteOff()
            || ! events[3].message.isPitchWheel())
        {
            error = "Perf event merge/same-sample ordering mismatch";
            return false;
        }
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
    prepareTracks(rate, block);

    // Plugins often allocate/reset DSP state on their first processBlock. Do one
    // silent block now, before the transport starts, so the first audible block
    // does not overrun the device buffer (observed as a single xrun at ~90 ms).
    if (! tracks.empty() && actualBlockSize.load() > 0)
    {
        juce::AudioBuffer<float> warmup(2, actualBlockSize.load());
        const auto wasPlaying = playing.load();
        playing = true;
        renderBlock(warmup, actualBlockSize.load());
        playing = wasPlaying;
        playhead = 0;
        resetEventCursorsTo(0);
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

void MixEngine::processEffects(const std::vector<std::unique_ptr<EffectSlot>>& effects,
                               juce::AudioBuffer<float>& buffer)
{
    for (const auto& effect : effects)
    {
        if (effect == nullptr || effect->bypass.load())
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

void MixEngine::renderBlock(juce::AudioBuffer<float>& buffer, int numSamples)
{
    buffer.clear();
    const juce::CriticalSection::ScopedTryLockType effectsGuard(effectsLock);
    const auto effectsSafe = effectsGuard.isLocked();
    const auto isPlaying = playing.load();
    const auto start = isPlaying ? playhead.load() : 0;
    const auto blockEnd = start + numSamples;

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

    // Structural graph edits are published on the message thread under
    // effectsLock. Try-lock keeps the audio thread non-blocking; the next block
    // resumes as soon as the edit is complete.
    if (! effectsSafe)
    {
        mixMetronome(buffer, numSamples, isPlaying);
        updateMeters();
        return;
    }

    for (auto& bus : buses)
        if (bus->buffer.getNumSamples() >= numSamples)
            bus->buffer.clear();

    for (auto& track : tracks)
    {
        const auto muted = track->mute.load();
        auto releasePending = false;
        {
            // Leave pending set if the control thread is editing; retry next block.
            const juce::SpinLock::ScopedTryLockType eventLock(track->eventsLock);
            if (! eventLock.isLocked())
                continue;

            track->midi.clear();
            releasePending = track->pendingAllNotesOff.exchange(false);
            if (releasePending)
            {
                if (track->plugin != nullptr)
                {
                    for (int ch = 0; ch < 16; ++ch)
                    {
                        for (int note = 0; note < 128; ++note)
                        {
                            if (track->activeNotes[(size_t) ch][(size_t) note] > 0)
                            {
                                track->midi.addEvent(juce::MidiMessage::noteOff(ch + 1, note), 0);
                                track->activeNotes[(size_t) ch][(size_t) note] = 0;
                            }
                        }
                    }

                    for (int ch = 0; ch < 16; ++ch)
                    {
                        if (track->sustainPedal[(size_t) ch])
                        {
                            track->midi.addEvent(juce::MidiMessage::controllerEvent(ch + 1, 64, 0), 0);
                            track->sustainPedal[(size_t) ch] = false;
                        }
                    }

                    track->midi.addEvent(juce::MidiMessage::allNotesOff(1), 0);
                }

                if (track->sf2 != nullptr)
                    track->sf2->allNotesOff();

                for (auto& channelNotes : track->activeNotes)
                    channelNotes.fill(0);
                track->sustainPedal.fill(false);
            }

            if (! muted && isPlaying && playing.load())
            {
                while (track->eventCursor < track->events.size()
                       && track->events[track->eventCursor].sample < blockEnd)
                {
                    const auto& event = track->events[track->eventCursor];
                    const auto offset = (int) juce::jlimit<int64_t>((int64_t) 0, (int64_t) (numSamples - 1), event.sample - start);
                    const auto& message = event.message;
                    const auto channel = juce::jlimit(0, 15, message.getChannel() - 1);

                    if (message.isNoteOn())
                    {
                        const auto note = juce::jlimit(0, 127, message.getNoteNumber());
                        auto& count = track->activeNotes[(size_t) channel][(size_t) note];
                        if (count < 255)
                            ++count;
                    }
                    else if (message.isNoteOff())
                    {
                        const auto note = juce::jlimit(0, 127, message.getNoteNumber());
                        auto& count = track->activeNotes[(size_t) channel][(size_t) note];
                        if (count > 0)
                            --count;
                    }

                    if (message.isControllerOfType(64))
                        track->sustainPedal[(size_t) channel] = message.getControllerValue() >= 64;

                    track->midi.addEvent(message, offset);
                    ++track->eventCursor;
                }
            }
        }

        if ((muted && (track->plugin == nullptr || ! releasePending))
            || (track->plugin == nullptr && track->sf2 == nullptr && track->audio == nullptr))
            continue;
        // Stopped transport still processes live VST3 instruments so GUI keyboard
        // auditioning and effect tails stay audible while editing plugin windows.
        if (! isPlaying && track->plugin == nullptr)
            continue;

        if (track->buffer.getNumChannels() < 2 || track->buffer.getNumSamples() < numSamples)
            continue;

        track->buffer.clear();

        if (track->audio != nullptr)
        {
            const auto* asset = track->audio.get();
            const auto assetChannels = asset->getNumChannels();
            const auto assetSamples = asset->getNumSamples();
            auto* left = track->buffer.getWritePointer(0);
            auto* right = track->buffer.getWritePointer(1);
            for (int i = 0; i < numSamples; ++i)
            {
                const auto sourceIndex = start + i;
                if (sourceIndex < 0 || sourceIndex >= assetSamples)
                    continue;
                const auto l = asset->getSample(0, (int) sourceIndex);
                left[i] = l;
                right[i] = assetChannels > 1 ? asset->getSample(1, (int) sourceIndex) : l;
            }
        }
        else if (track->sf2 != nullptr)
        {
            auto* left = track->buffer.getWritePointer(0);
            auto* right = track->buffer.getWritePointer(1);
            int cursor = 0;
            for (const auto metadata : track->midi)
            {
                const auto offset = juce::jlimit(0, numSamples, metadata.samplePosition);
                if (offset > cursor)
                {
                    track->sf2->render(left + cursor, right + cursor, offset - cursor);
                    cursor = offset;
                }
                const auto message = metadata.getMessage();
                if (message.isNoteOn())
                    track->sf2->noteOn(message.getNoteNumber(), message.getFloatVelocity());
                else if (message.isNoteOff())
                    track->sf2->noteOff(message.getNoteNumber());
                else if (message.isController())
                {
                    sf2ControlChangeCount.fetch_add(1, std::memory_order_relaxed);
                    track->sf2->controlChange(message.getControllerNumber(),
                                              message.getControllerValue());
                }
                else if (message.isPitchWheel())
                {
                    sf2PitchBendCount.fetch_add(1, std::memory_order_relaxed);
                    track->sf2->pitchBend(message.getPitchWheelValue());
                }
            }
            if (cursor < numSamples)
                track->sf2->render(left + cursor, right + cursor, numSamples - cursor);
        }
        else
        {
            if (! track->plugin->isSuspended())
                track->plugin->processBlock(track->buffer, track->midi);
        }

        if (muted)
            continue;

        const juce::AudioBuffer<float>* audibleBuffer = &track->buffer;
        bool hasEnabledEffect = false;
        for (const auto& effect : track->effects)
            if (effect != nullptr
                && (effect->plugin != nullptr || effect->builtin != nullptr)
                && ! effect->bypass.load())
            {
                hasEnabledEffect = true;
                break;
            }

        if (hasEnabledEffect
            && track->effectsScratch.getNumChannels() >= 2
            && track->effectsScratch.getNumSamples() >= numSamples)
        {
            track->effectsScratch.clear();
            for (int channel = 0; channel < 2; ++channel)
            {
                const auto sourceChannel = juce::jmin(channel, track->buffer.getNumChannels() - 1);
                track->effectsScratch.copyFrom(channel, 0, track->buffer, sourceChannel, 0, numSamples);
            }
            processEffects(track->effects, track->effectsScratch);
            audibleBuffer = &track->effectsScratch;
        }

        float peak = 0.0f;
        for (int channel = 0; channel < audibleBuffer->getNumChannels(); ++channel)
            peak = juce::jmax(peak, audibleBuffer->getMagnitude(channel, 0, numSamples));
        if (peak > track->peak.load())
            track->peak = peak;

        const juce::SpinLock::ScopedTryLockType mixGuard(track->mixLock);
        if (! mixGuard.isLocked())
            continue;

        const auto baseGain = track->gain.load();
        const auto basePan = track->pan.load();
        const auto sourceChannels = audibleBuffer->getNumChannels();
        const auto sourceLeft = audibleBuffer->getReadPointer(0);
        const auto sourceRight = audibleBuffer->getReadPointer(
            sourceChannels > 1 ? 1 : 0);
        auto* outputLeft = track->buffer.getWritePointer(0);
        auto* outputRight = track->buffer.getWritePointer(1);

        for (int i = 0; i < numSamples; ++i)
        {
            const auto sample = start + i;
            const auto volume = baseGain
                              * evalCurve(track->automation.volume, sample, 1.0f)
                              * track->folderGain
                              * evalCurve(track->folderAutomation, sample, 1.0f);
            const auto pan = juce::jlimit(-1.0f, 1.0f,
                                          evalCurve(track->automation.pan, sample, basePan));
            const auto leftPan = juce::jlimit(0.0f, 1.0f, 1.0f - pan);
            const auto rightPan = juce::jlimit(0.0f, 1.0f, 1.0f + pan);
            outputLeft[i] = sourceLeft[i] * volume * leftPan;
            outputRight[i] = sourceRight[i] * volume * rightPan;
        }

        if (track->targetBusIndex >= 0
            && track->targetBusIndex < (int) buses.size())
        {
            auto& target = *buses[(size_t) track->targetBusIndex];
            if (target.buffer.getNumChannels() >= 2
                && target.buffer.getNumSamples() >= numSamples)
            {
                target.buffer.addFrom(0, 0, track->buffer, 0, 0, numSamples);
                target.buffer.addFrom(1, 0, track->buffer, 1, 0, numSamples);
            }
        }
        else
        {
            if (buffer.getNumChannels() > 0)
                buffer.addFrom(0, 0, track->buffer, 0, 0, numSamples);
            if (buffer.getNumChannels() > 1)
                buffer.addFrom(1, 0, track->buffer, 1, 0, numSamples);
        }

        for (const auto& send : track->sends)
        {
            if (send.amount <= 0.0f)
                continue;
            if (send.busIndex >= 0 && send.busIndex < (int) buses.size())
            {
                auto& target = *buses[(size_t) send.busIndex];
                if (target.buffer.getNumChannels() >= 2
                    && target.buffer.getNumSamples() >= numSamples)
                {
                    target.buffer.addFrom(0, 0, track->buffer, 0, 0, numSamples, send.amount);
                    target.buffer.addFrom(1, 0, track->buffer, 1, 0, numSamples, send.amount);
                }
            }
            else
            {
                if (buffer.getNumChannels() > 0)
                    buffer.addFrom(0, 0, track->buffer, 0, 0, numSamples, send.amount);
                if (buffer.getNumChannels() > 1)
                    buffer.addFrom(1, 0, track->buffer, 1, 0, numSamples, send.amount);
            }
        }
    }

    for (auto& bus : buses)
    {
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
                bus->effectsScratch.copyFrom(channel, 0, bus->buffer, channel, 0, numSamples);
            processEffects(bus->effects, bus->effectsScratch);
            for (int channel = 0; channel < 2; ++channel)
                bus->buffer.copyFrom(channel, 0, bus->effectsScratch, channel, 0, numSamples);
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
            const auto volume = baseGain * evalCurve(bus->automation.volume, sample, 1.0f);
            const auto pan = juce::jlimit(-1.0f, 1.0f,
                                          evalCurve(bus->automation.pan, sample, basePan));
            const auto leftPan = juce::jlimit(0.0f, 1.0f, 1.0f - pan);
            const auto rightPan = juce::jlimit(0.0f, 1.0f, 1.0f + pan);
            if (buffer.getNumChannels() > 0)
                buffer.addSample(0, i, left[i] * volume * leftPan);
            if (buffer.getNumChannels() > 1)
                buffer.addSample(1, i, right[i] * volume * rightPan);
        }
    }

    if (! masterEffects.empty())
    {
        bool hasEnabledEffect = false;
        for (const auto& effect : masterEffects)
            if (effect != nullptr
                && (effect->plugin != nullptr || effect->builtin != nullptr)
                && ! effect->bypass.load())
            {
                hasEnabledEffect = true;
                break;
            }

        if (hasEnabledEffect
            && masterFxScratch.getNumChannels() >= 2
            && masterFxScratch.getNumSamples() >= numSamples)
        {
            masterFxScratch.clear();
            for (int channel = 0; channel < 2; ++channel)
            {
                if (channel < buffer.getNumChannels())
                    masterFxScratch.copyFrom(channel, 0, buffer, channel, 0, numSamples);
                else if (buffer.getNumChannels() > 0)
                    masterFxScratch.copyFrom(channel, 0, buffer, 0, 0, numSamples);
            }

            processEffects(masterEffects, masterFxScratch);
            for (int channel = 0; channel < juce::jmin(2, buffer.getNumChannels()); ++channel)
                buffer.copyFrom(channel, 0, masterFxScratch, channel, 0, numSamples);
        }
    }

    {
        const juce::SpinLock::ScopedTryLockType mixGuard(masterMixLock);
        const MixAutomation* automation = mixGuard.isLocked() ? &masterAutomation : nullptr;
        const auto baseGain = (float) cfg.masterGain * masterGain.load();
        const auto basePan = masterPan.load();
        auto* left = buffer.getNumChannels() > 0 ? buffer.getWritePointer(0) : nullptr;
        auto* right = buffer.getNumChannels() > 1 ? buffer.getWritePointer(1) : nullptr;
        for (int i = 0; i < numSamples; ++i)
        {
            const auto sample = start + i;
            const auto volume = baseGain * (automation != nullptr
                                          ? evalCurve(automation->volume, sample, 1.0f)
                                          : 1.0f);
            const auto pan = juce::jlimit(
                -1.0f, 1.0f,
                automation != nullptr ? evalCurve(automation->pan, sample, basePan) : basePan);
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
