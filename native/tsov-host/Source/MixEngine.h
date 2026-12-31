#pragma once

#include <juce_audio_devices/juce_audio_devices.h>
#include <juce_audio_formats/juce_audio_formats.h>
#include <juce_audio_processors/juce_audio_processors.h>

#include "BuiltinEffect.h"
#include "SF2Synth.h"

#include <array>
#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

namespace tsov
{
struct MixNote
{
    int64_t startSample = 0;
    int64_t endSample = 0;
    int note = 60;
    float velocity = 0.8f;
};

struct MixTrackInfo
{
    juce::String name;
    float gain = 1.0f;
    float pan = 0.0f;
    bool mute = false;
    int noteCount = 0;
};

struct MixTimedEvent
{
    int64_t sample = 0;
    juce::MidiMessage message;
};

struct MixPerfEvent
{
    int64_t sample = 0;
    juce::MidiMessage message;
};

struct MixCurvePoint
{
    int64_t sample = 0;
    float value = 1.0f;
};

struct MixAutomation
{
    std::vector<MixCurvePoint> volume;
    std::vector<MixCurvePoint> pan;
};

inline float evalCurve(const std::vector<MixCurvePoint>& pts, int64_t sample, float fallback)
{
    if (pts.empty())
        return fallback;
    if (sample <= pts.front().sample)
        return pts.front().value;
    if (sample >= pts.back().sample)
        return pts.back().value;

    for (size_t i = 1; i < pts.size(); ++i)
    {
        const auto& b = pts[i];
        if (sample > b.sample)
            continue;

        const auto& a = pts[i - 1];
        const auto span = b.sample - a.sample;
        if (span <= 0)
            return b.value;
        const auto position = (float) (sample - a.sample) / (float) span;
        return a.value + (b.value - a.value) * position;
    }

    return pts.back().value;
}

// Multi-track real-time engine used by the v0.2 live path.
// The audio thread only reads an immutable graph snapshot and never takes the
// control mutation lock. Structural edits are built on the control thread,
// prepared there, and then published with a single shared-pointer swap.
class MixEngine final : public juce::AudioIODeviceCallback
{
public:
    struct EffectSlot
    {
        juce::String uid;
        juce::String name;
        juce::String pluginPath;
        uint64_t instanceGeneration = 1;
        std::unique_ptr<juce::AudioPluginInstance> plugin;
        std::unique_ptr<BuiltinEffect> builtin;
        std::atomic<bool> bypass { false };
        std::atomic<bool> exclusive { false };
        std::atomic<int> inFlight { 0 };
        // Held by PluginPinGuard. Retire only releases resources at zero.
        std::atomic<int> externalPins { 0 };
        juce::MidiBuffer emptyMidi;
        juce::AudioBuffer<float> scratch;
        double preparedSampleRate = 0.0;
        int preparedBlockSize = 0;
    };

    struct SendSlot
    {
        juce::String busName;
        int busIndex = -1;
        float amount = 0.0f;
    };

    struct Track
    {
        juce::String uid;
        juce::String name;
        uint64_t sourceGeneration = 1;
        // Source objects may be shared by copy-on-write graph nodes. Effect
        // structural edits replace only the node and keep the source identity.
        std::shared_ptr<juce::AudioPluginInstance> plugin;
        std::shared_ptr<SF2Synth> sf2;
        std::shared_ptr<juce::AudioBuffer<float>> audio;
        juce::AudioBuffer<float> buffer;
        juce::AudioBuffer<float> effectsScratch;
        juce::MidiBuffer midi;
        std::vector<MixTimedEvent> events;
        size_t eventCursor = 0;
        std::vector<MixNote> notes;
        std::vector<std::shared_ptr<EffectSlot>> effects;
        std::atomic<float> peak { 0.0f };
        std::atomic<float> gain { 1.0f };
        std::atomic<float> pan { 0.0f };
        std::atomic<bool> mute { false };
        std::atomic<bool> testPattern { false };
        std::atomic<bool> sourceExclusive { false };
        std::atomic<int> sourceInFlight { 0 };
        std::atomic<int> externalPins { 0 };
        int silentBlocks { 0 };
        float lastBlockPeak { 0.0f };
        bool stageActive { false };
        std::atomic<bool> editorOpen { false };
        std::atomic<double> lastRenderUs { 0.0 };
        juce::String busName { "master" };
        int targetBusIndex = -1;
        std::vector<SendSlot> sends;
        MixAutomation automation;
        float folderGain = 1.0f;
        std::vector<MixCurvePoint> folderAutomation;
        std::array<std::array<uint8_t, 128>, 16> activeNotes {};
        std::array<bool, 16> sustainPedal {};
        std::atomic<bool> pendingAllNotesOff { false };
        int noteOffset = 0;
        bool dormant = false;
        mutable juce::SpinLock eventsLock;
        mutable juce::SpinLock mixLock;
        double preparedSampleRate = 0.0;
        int preparedBlockSize = 0;
    };

    struct Bus
    {
        juce::String uid;
        juce::String name;
        juce::AudioBuffer<float> buffer;
        juce::AudioBuffer<float> effectsScratch;
        std::vector<std::shared_ptr<EffectSlot>> effects;
        std::atomic<float> gain { 1.0f };
        std::atomic<float> pan { 0.0f };
        std::atomic<bool> mute { false };
        MixAutomation automation;
        mutable juce::SpinLock mixLock;
    };

    struct MixBusInfo
    {
        juce::String name;
        float gain = 1.0f;
        float pan = 0.0f;
        bool mute = false;
    };

    struct MixTrackMixInfo
    {
        juce::String busName { "master" };
        std::vector<SendSlot> sends;
        MixAutomation automation;
        float folderGain = 1.0f;
        std::vector<MixCurvePoint> folderAutomation;
    };

    struct OfflineBounceStemResult
    {
        int track = -1;
        juce::String name;
        juce::String wavPath;
        double peakDbfs = -144.0;
        double rmsDbfs = -144.0;
    };

    struct OfflineBounceRequest
    {
        juce::String outWavPath;
        juce::String stemsDirPath;
        double startSec = 0.0;
        double durationSec = 0.0;
        int bitDepth = 16;
        std::vector<int> tracksFilter;
    };

    struct OfflineBounceResult
    {
        juce::String outWavPath;
        juce::String stemsDirPath;
        std::vector<OfflineBounceStemResult> stems;
        double durationSec = 0.0;
        double sampleRate = 0.0;
        double elapsedMs = 0.0;
        double masterPeakDbfs = -144.0;
        double masterRmsDbfs = -144.0;
    };

    struct Config
    {
        juce::String deviceSubstring;
        juce::String deviceTypeSubstring;
        double sampleRate = 48000.0;
        int blockSize = 128;
        int inputChannels = 0;
        bool monitorInput = false;
        double masterGain = 1.0;
    };

    struct GraphSnapshot
    {
        std::vector<std::shared_ptr<Track>> tracks;
        std::vector<std::shared_ptr<Bus>> buses;
        std::vector<std::shared_ptr<EffectSlot>> masterEffects;
        uint64_t revision = 0;
    };

    struct StagedTrackSource
    {
        std::unique_ptr<juce::AudioPluginInstance> plugin;
        std::unique_ptr<SF2Synth> sf2;
        std::unique_ptr<juce::AudioBuffer<float>> audio;
        juce::String name;
        juce::String uid;
        uint64_t generation = 1;
        int noteOffset = 0;
        float gain = 1.0f;
        float pan = 0.0f;
        bool testPattern = false;
        bool dormant = false;
        juce::AudioBuffer<float> renderBuffer;
        double preparedSampleRate = 0.0;
        int preparedBlockSize = 0;
    };

    struct StagingGraph
    {
        std::vector<std::shared_ptr<Track>> tracks;
        std::vector<std::shared_ptr<Bus>> buses;
        std::vector<std::shared_ptr<EffectSlot>> masterEffects;
        uint64_t baseRevision = 0;
    };

    // Keep the selected instrument/slot alive and, for state operations, mark
    // it exclusive until this guard is destroyed.
    class PluginPinGuard
    {
    public:
        ~PluginPinGuard();

        PluginPinGuard(const PluginPinGuard&) = delete;
        PluginPinGuard& operator=(const PluginPinGuard&) = delete;

        juce::AudioPluginInstance* getPlugin() const noexcept { return plugin; }
        EffectSlot* getEffectSlot() const noexcept { return effect; }
        Track* getTrack() const noexcept { return track; }
        bool isValid() const noexcept { return owner != nullptr; }
        bool isExclusive() const noexcept { return ownsExclusive; }
        std::shared_ptr<void> keepAlive() const noexcept { return owner; }

    private:
        friend class MixEngine;

        PluginPinGuard(std::shared_ptr<void> ownerToKeep,
                       juce::AudioPluginInstance* pluginToPin,
                       std::atomic<bool>* exclusiveToOwn,
                       std::atomic<int>* inFlightToWait,
                       std::atomic<int>* externalPinsToHold,
                       EffectSlot* effectToPin,
                       Track* trackToPin,
                       bool ownsExclusiveToHold) noexcept;

        std::shared_ptr<void> owner;
        juce::AudioPluginInstance* plugin = nullptr;
        std::atomic<bool>* exclusiveFlag = nullptr;
        std::atomic<int>* inFlightCounter = nullptr;
        std::atomic<int>* externalPinCounter = nullptr;
        EffectSlot* effect = nullptr;
        Track* track = nullptr;
        bool ownsExclusive = false;
    };

    class GraphTransaction
    {
    public:
        explicit GraphTransaction(MixEngine& engineToUse);

        GraphTransaction(const GraphTransaction&) = delete;
        GraphTransaction& operator=(const GraphTransaction&) = delete;

        bool cloneCurrentGraph(juce::String& error);
        StagingGraph& getStagingGraph() noexcept { return staging; }
        const StagingGraph& getStagingGraph() const noexcept { return staging; }

        bool replaceTrackSource(int trackIndex,
                                StagedTrackSource&& source,
                                juce::String& error);
        bool replaceTrackSource(const juce::String& trackUid,
                                StagedTrackSource&& source,
                                juce::String& error);
        bool insertTrack(int atIndex,
                         StagedTrackSource&& source,
                         int& outIndex,
                         juce::String& error);
        bool removeTrack(int trackIndex, juce::String& error);
        bool removeTrack(const juce::String& trackUid, juce::String& error);
        bool moveTracks(const std::vector<int>& newOrder, juce::String& error);

        bool insertEffect(const juce::String& target,
                          int trackOrBusIndex,
                          int atIndex,
                          std::shared_ptr<EffectSlot> slot,
                          juce::String& error);
        bool replaceEffect(const juce::String& target,
                           int trackOrBusIndex,
                           int fxIndex,
                           std::shared_ptr<EffectSlot> newSlot,
                           juce::String& error);
        bool removeEffect(const juce::String& target,
                          int trackOrBusIndex,
                          int fxIndex,
                          juce::String& error);
        bool reorderEffects(const juce::String& target,
                            int trackOrBusIndex,
                            const std::vector<int>& order,
                            juce::String& error);

        bool addBus(const juce::String& name,
                    float gain,
                    float pan,
                    bool mute,
                    int& outIndex,
                    juce::String& error,
                    const juce::String& uid = {});
        bool removeBus(int busIndex, juce::String& error);
        bool removeBus(const juce::String& busUid, juce::String& error);

        bool commit(uint64_t& outRevision,
                    std::vector<std::shared_ptr<Track>>& retiredTracks,
                    std::vector<std::shared_ptr<EffectSlot>>& retiredEffects,
                    std::vector<std::shared_ptr<Bus>>& retiredBuses,
                    juce::String& error);

    private:
        MixEngine& engine;
        StagingGraph staging;
    };

    MixEngine();
    ~MixEngine() override;

    void configure(const Config& config);
    bool open(const Config& config, juce::String& error);
    // Release the audio device but keep plugins/tracks resident: the next Play
    // only re-opens the device instead of rebuilding the whole sidecar.
    bool openDevice(juce::String& error);
    void releaseDevice();
    bool deviceRunning() const { return running.load(std::memory_order_acquire); }
    void close();

    int addTrack(std::unique_ptr<juce::AudioPluginInstance> instance,
                 const juce::String& name = {},
                 float gain = 1.0f,
                 float pan = 0.0f,
                 int noteOffset = 0,
                 bool testPattern = false);
    int addSf2Track(std::unique_ptr<SF2Synth> synth,
                    const juce::String& name = {},
                    float gain = 1.0f,
                    float pan = 0.0f,
                    int noteOffset = 0,
                    bool testPattern = false);
    int addAudioTrack(std::unique_ptr<juce::AudioBuffer<float>> audio,
                      const juce::String& name = {},
                      float gain = 1.0f,
                      float pan = 0.0f);
    int addDormantTrack(const juce::String& name = {},
                        float gain = 1.0f,
                        float pan = 0.0f);
    void clearTracks();
    int trackCount() const;
    MixTrackInfo trackInfo(int index) const;
    float trackPeak(int index) const;
    void setTrackGain(int index, float gain);
    void setTrackPan(int index, float pan);
    void setTrackMute(int index, bool mute);
    void setTrackEditorOpen(int trackIndex, bool open);
    void setNotes(int index,
                  std::vector<MixNote> notes,
                  std::vector<MixPerfEvent> perfEvents = {});
    MixTrackMixInfo trackMixInfo(int index) const;

    int addBus(const juce::String& name,
               float gain = 1.0f,
               float pan = 0.0f,
               bool mute = false);
    void clearBuses();
    int busCount() const;
    juce::String busName(int busIndex) const;
    int busIndexForName(const juce::String& busName) const;
    MixBusInfo busInfo(int busIndex) const;
    MixBusInfo masterMixInfo() const;
    void setTrackRouting(int trackIndex,
                         const juce::String& busName,
                         std::vector<SendSlot> sends);
    void setTrackAutomation(int trackIndex,
                            MixAutomation autoData,
                            float folderGain,
                            std::vector<MixCurvePoint> folderAuto);
    void setBusMix(const juce::String& busName,
                   float gain,
                   float pan,
                   bool mute,
                   const MixAutomation* autoData = nullptr);
    void setMasterMix(float gain,
                      float pan,
                      const MixAutomation* autoData = nullptr);

    bool addTrackEffect(int trackIndex,
                        std::unique_ptr<juce::AudioPluginInstance> plugin,
                        const juce::String& name,
                        const juce::String& pluginPath,
                        bool bypass = false);
    bool addMasterEffect(std::unique_ptr<juce::AudioPluginInstance> plugin,
                         const juce::String& name,
                         const juce::String& pluginPath,
                         bool bypass = false);
    bool addTrackBuiltinEffect(int trackIndex,
                               std::unique_ptr<BuiltinEffect> builtin,
                               const juce::String& name,
                               bool bypass = false);
    bool addMasterBuiltinEffect(std::unique_ptr<BuiltinEffect> builtin,
                                const juce::String& name,
                                bool bypass = false);
    bool addBusEffect(int busIndex,
                      std::unique_ptr<juce::AudioPluginInstance> plugin,
                      const juce::String& name,
                      const juce::String& pluginPath,
                      bool bypass = false);
    bool addBusEffect(const juce::String& busName,
                      std::unique_ptr<juce::AudioPluginInstance> plugin,
                      const juce::String& name,
                      const juce::String& pluginPath,
                      bool bypass = false);
    bool addBusBuiltinEffect(int busIndex,
                             std::unique_ptr<BuiltinEffect> builtin,
                             const juce::String& name,
                             bool bypass = false);
    bool addBusBuiltinEffect(const juce::String& busName,
                             std::unique_ptr<BuiltinEffect> builtin,
                             const juce::String& name,
                             bool bypass = false);
    bool setBuiltinEffectParams(const juce::String& target,
                                int trackIndex,
                                int fxIndex,
                                const juce::var& params,
                                juce::String& error);
    bool setEffectBypass(const juce::String& target,
                         int trackIndex,
                         int fxIndex,
                         bool bypass);
    // Legacy lookup only. Main.cpp keeps compiling through this signature,
    // but state/parameter mutations must use pinPlugin() before touching it.
    juce::AudioPluginInstance* findPlugin(const juce::String& target,
                                          int trackIndex,
                                          int fxIndex,
                                          juce::String* outName = nullptr,
                                          juce::String* outPath = nullptr) const;

    bool prepareTrackSource(StagedTrackSource& staged, juce::String& error);
    bool prepareEffectSlot(std::shared_ptr<EffectSlot>& slot,
                           int scratchBlockSize,
                           juce::String& error);
    bool cloneCurrentGraph(StagingGraph& staged) const;
    bool commitGraphTransaction(
        StagingGraph&& staged,
        uint64_t& outRevision,
        std::vector<std::shared_ptr<Track>>& retiredTracks,
        std::vector<std::shared_ptr<EffectSlot>>& retiredEffects,
        std::vector<std::shared_ptr<Bus>>& retiredBuses);

    // Exclusive pin for load_state/save_state/apply_params. When exclusive is
    // true, the guard marks the hazard, waits for its in-flight counter to hit
    // zero, and clears the hazard in its destructor.
    std::shared_ptr<PluginPinGuard> pinPlugin(const juce::String& target,
                                              int trackIndex,
                                              int fxIndex,
                                              juce::String& error,
                                              bool exclusive = true,
                                              int timeoutMs = 200);

    // Drop-editor window first, then call this. If the audio fence times out,
    // objects stay queued and are never released from the wrong thread.
    bool waitForAudioFence();
    void retireObjects(std::vector<std::shared_ptr<Track>> retiredTracks,
                       std::vector<std::shared_ptr<EffectSlot>> retiredEffects,
                       std::vector<std::shared_ptr<Bus>> retiredBuses);
    uint64_t retiredObjectCount() const { return retiredCount.load(std::memory_order_acquire); }

    uint64_t graphRevision() const { return publishedRevision.load(std::memory_order_acquire); }
    std::shared_ptr<const GraphSnapshot> currentSnapshot() const;

    void play();
    void resume();
    void pause();
    void seek(int64_t sample);
    void setLoop(int64_t startSample, int64_t endSample);
    void clearLoop();
    int64_t loopStartSamples() const { return loopStart.load(); }
    int64_t loopEndSamples() const { return loopEnd.load(); }
    void stop();
    bool isPlaying() const { return playing.load(); }
    int64_t playheadSamples() const { return playhead.load(); }
    void setMetronome(bool enabled, double tempoBpm = -1.0, int num = -1, int den = -1);
    void setTempoAndSignature(double tempoBpm, int num, int den);
    double getTempoBpm() const { return tempoBpm.load(); }
    int getTimeSignatureNumerator() const { return timeSigNum.load(); }
    int getTimeSignatureDenominator() const { return timeSigDen.load(); }
    bool isMetronomeEnabled() const { return metronomeEnabled.load(); }
    bool runTransportNoteReleaseSelfTest(juce::String& error);
    static bool runMetronomeAndMeterSelfTest(juce::String& error);
    static bool runMixGraphSelfTest(juce::String& error);
    static bool runHotSwapStressSelfTest(juce::String& error);
    static bool runParallelRenderAndOfflineBounceSelfTest(juce::String& error);

    bool offlineBounce(const OfflineBounceRequest& req,
                       OfflineBounceResult& res,
                       juce::String& error);

    // Records the active input channels to a 24-bit WAV via a background writer.
    bool startRecording(const juce::File& file, int numChannels, juce::String& error);
    void stopRecording();
    bool isRecording() const { return recording.load(); }
    int64_t recordedFrames() const { return recordFrames.load(); }
    int recordingDropouts() const { return recordDropouts.load(); }

    void runNull(int blocks);

    void audioDeviceIOCallbackWithContext(const float* const* inputChannelData,
                                          int numInputChannels,
                                          float* const* outputChannelData,
                                          int numOutputChannels,
                                          int numSamples,
                                          const juce::AudioIODeviceCallbackContext& context) override;
    void audioDeviceAboutToStart(juce::AudioIODevice* device) override;
    void audioDeviceStopped() override;

    juce::String deviceName() const;
    juce::String deviceTypeName() const;
    double sampleRate() const { return actualSampleRate.load(); }
    int blockSize() const { return actualBlockSize.load(); }
    int64_t framesRendered() const { return frames.load(); }
    int callbackCount() const { return callbacks.load(); }
    double renderLoad() const { return smoothedRenderLoad.load(std::memory_order_acquire); }
    double peakRenderLoad() const { return peakRenderLoadValue.load(std::memory_order_acquire); }
    double budgetUs() const { return lastBudgetUs.load(std::memory_order_acquire); }
    double trackLastRenderUs(int index) const;
    juce::var schedulerState() const;
    int xrunCount() const;
    int outputLatencySamples() const;
    float inputPeak() const { return inputPeakValue.load(); }
    float masterPeak() const { return masterPeakValue.load(); }
    float masterPeakL() const { return masterMeterL.load(); }
    float masterPeakR() const { return masterMeterR.load(); }
    juce::Array<double> availableSampleRates() const;
    juce::Array<int> availableBufferSizes() const;

private:
    class AudioCallbackGuard;
    class SourceInFlightGuard;
    class SlotInFlightGuard;

    struct RetiredGraphObjects
    {
        std::vector<std::shared_ptr<Track>> tracks;
        std::vector<std::shared_ptr<EffectSlot>> effects;
        std::vector<std::shared_ptr<Bus>> buses;
    };

    void prepareTracks(double sampleRate, int blockSize);
    void releaseTracks();
    void buildTestPattern(Track& track, double sampleRate);
    void renderBlock(juce::AudioBuffer<float>& buffer, int numSamples);
    void renderBlockInternal(juce::AudioBuffer<float>& buffer,
                             int numSamples,
                             const std::vector<uint8_t>* enabledTracks);
    void processTrackStage(Track& track,
                           int trackIndex,
                           int64_t start,
                           int numSamples,
                           bool isPlaying);
    void consumeRenderJob(uint64_t generation, bool helper = false);
    void renderWorkerLoop(bool helper);
    void startRenderWorkerPool();
    void stopRenderWorkerPool();
    void finishRenderLoad(int64_t startTicks, int numSamples);
    static bool hasActiveNotesOrPedal(const Track& track);
    void mixMetronome(juce::AudioBuffer<float>& buffer, int numSamples, bool isPlaying);
    void releaseActiveNotes();
    void resetEventCursorsTo(int64_t sample);
    static void processEffects(const std::vector<std::shared_ptr<EffectSlot>>& effects,
                               juce::AudioBuffer<float>& buffer);
    static void resolveTrackRouting(Track& track,
                                    const std::vector<std::shared_ptr<Bus>>& busList);

    juce::String makeUid(const juce::String& prefix);
    double preparationSampleRate() const;
    int preparationBlockSize() const;
    void ensureTrackBuffers(Track& track, double rate, int blockSize);
    std::shared_ptr<Track> makeTrackFromStaged(StagedTrackSource&& source,
                                               const juce::String& fallbackName);
    std::shared_ptr<Track> cloneTrackForSourceReplacement(
        const std::shared_ptr<Track>& oldTrack,
        StagedTrackSource&& source);
    std::shared_ptr<Track> cloneTrackForEffectEdit(
        const std::shared_ptr<Track>& oldTrack);
    std::shared_ptr<Bus> cloneBusForEffectEdit(
        const std::shared_ptr<Bus>& oldBus);
    std::shared_ptr<EffectSlot> findControlEffectLocked(const juce::String& target,
                                                        int trackIndex,
                                                        int fxIndex);
    std::vector<std::shared_ptr<EffectSlot>>* effectListForTargetLocked(
        const juce::String& target,
        int trackIndex);
    const std::vector<std::shared_ptr<EffectSlot>>* effectListForTarget(
        const GraphSnapshot& snapshot,
        const juce::String& target,
        int trackIndex) const;
    std::shared_ptr<const GraphSnapshot> buildControlSnapshotLocked() const;
    void publishSnapshot(std::shared_ptr<const GraphSnapshot> snapshot);
    void publishControlGraphLocked();
    void resolveAllRoutingLocked();
    void enqueueRetiredLocked(RetiredGraphObjects&& retired);
    void enqueueRetired(const std::vector<std::shared_ptr<Track>>& retiredTracks,
                        const std::vector<std::shared_ptr<EffectSlot>>& retiredEffects,
                        const std::vector<std::shared_ptr<Bus>>& retiredBuses);
    void drainRetireQueue();
    void releaseRetiredObject(const std::shared_ptr<Track>& track);
    void releaseRetiredObject(const std::shared_ptr<EffectSlot>& effect);
    void releaseRetiredObject(const std::shared_ptr<Bus>& bus);
    bool isAudioThread() const;

    juce::AudioDeviceManager deviceManager;
    Config cfg;

    std::atomic<double> actualSampleRate { 0.0 };
    std::atomic<int> actualBlockSize { 0 };
    std::atomic<int64_t> frames { 0 };
    std::atomic<int> callbacks { 0 };
    std::atomic<int64_t> playhead { 0 };
    std::atomic<int64_t> loopStart { -1 };
    std::atomic<int64_t> loopEnd { -1 };
    std::atomic<bool> playing { false };
    std::atomic<float> inputPeakValue { 0.0f };
    std::atomic<float> masterPeakValue { 0.0f };
    std::atomic<float> masterMeterL { 0.0f };
    std::atomic<float> masterMeterR { 0.0f };
    std::atomic<bool> metronomeEnabled { false };
    std::atomic<double> tempoBpm { 120.0 };
    std::atomic<int> timeSigNum { 4 };
    std::atomic<int> timeSigDen { 4 };
    std::atomic<float> masterGain { 1.0f };
    std::atomic<float> masterPan { 0.0f };
    std::atomic<int64_t> sf2ControlChangeCount { 0 };
    std::atomic<int64_t> sf2PitchBendCount { 0 };

    std::atomic<bool> running { false };
    mutable juce::CriticalSection controlMutationLock;
    double preparedSampleRate = 0.0;
    int preparedBlockSize = 0;

    std::vector<std::shared_ptr<Track>> controlTracks;
    std::vector<std::shared_ptr<Bus>> controlBuses;
    std::vector<std::shared_ptr<EffectSlot>> controlMasterEffects;

    mutable juce::SpinLock snapshotLock;
    std::shared_ptr<const GraphSnapshot> activeSnapshot;
    std::atomic<uint64_t> publishedRevision { 0 };
    std::atomic<uint64_t> nextObjectId { 0 };

    std::atomic<int> audioCallbacksInFlight { 0 };
    std::atomic<uint64_t> audioCallbackEpoch { 0 };

    mutable juce::CriticalSection retireLock;
    std::vector<std::shared_ptr<Track>> retireQueueTracks;
    std::vector<std::shared_ptr<EffectSlot>> retireQueueEffects;
    std::vector<std::shared_ptr<Bus>> retireQueueBuses;
    std::atomic<uint64_t> retiredCount { 0 };

    MixAutomation masterAutomation;
    mutable juce::SpinLock masterMixLock;

    juce::TimeSliceThread recordThread { "tsov-record" };
    std::unique_ptr<juce::AudioFormatWriter::ThreadedWriter> recordWriter;
    juce::AudioBuffer<float> recordBuffer;
    std::atomic<bool> recording { false };
    std::atomic<int64_t> recordFrames { 0 };
    std::atomic<int> recordDropouts { 0 };
    int recordChannels = 0;

    struct RenderJob
    {
        std::array<int, 256> order {};
        bool ordered = false;
        const GraphSnapshot* snapshot = nullptr;
        const std::vector<uint8_t>* enabledTracks = nullptr;
        int64_t start = 0;
        int numSamples = 0;
        bool isPlaying = false;
        int totalTracks = 0;
    };

    std::vector<std::thread> renderWorkers;
    std::vector<uint64_t> performanceCores;
    std::vector<uint64_t> helperCores;
    bool measureSchedule = false;
    struct RenderStats
    {
        std::array<std::atomic<uint64_t>, 64> starts {};
        std::atomic<uint64_t> blocks { 0 }, late { 0 }, totalUs { 0 };
    };
    RenderStats liveStats, bounceStats;
    std::mutex renderWorkerMutex;
    std::condition_variable renderWorkerCv;
    std::condition_variable helperCv;
    RenderJob activeJob;
    // High 32 bits carry the generation; two 16-bit indices delimit the
    // unclaimed range [front, end). Packing both bounds means a late
    // worker can decline a completed previous job without reading activeJob
    // while the next job is being prepared.
    // Tagging prevents a worker finishing the previous block from stealing
    // work from the next block before it has observed the new generation.
    std::atomic<uint64_t> jobNextTrackIndex { 0 };
    std::atomic<int> jobRemaining { 0 };
    std::atomic<uint64_t> jobGeneration { 0 };
    std::atomic<uint64_t> helperGeneration { 0 };
    std::atomic<bool> stopRenderWorkers { false };
    std::atomic<bool> workerRealtime { false };
    std::atomic<bool> renderWorkersStarted { false };

    std::atomic<double> lastBudgetUs { 0.0 };
    std::atomic<double> smoothedRenderLoad { 0.0 };
    std::atomic<double> peakRenderLoadValue { 0.0 };

    std::mutex bounceMutex;
};
} // namespace tsov
