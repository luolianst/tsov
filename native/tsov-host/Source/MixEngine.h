#pragma once

#include <juce_audio_devices/juce_audio_devices.h>
#include <juce_audio_formats/juce_audio_formats.h>
#include <juce_audio_processors/juce_audio_processors.h>

#include "BuiltinEffect.h"
#include "SF2Synth.h"

#include <array>
#include <atomic>
#include <cstdint>
#include <memory>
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
// One AudioIODeviceCallback owns all instrument tracks and a simple
// track -> bus -> master mix graph. MIDI events are scheduled sample-accurately.
class MixEngine final : public juce::AudioIODeviceCallback
{
public:
    struct EffectSlot
    {
        juce::String name;
        juce::String pluginPath;
        std::unique_ptr<juce::AudioPluginInstance> plugin;
        std::unique_ptr<BuiltinEffect> builtin;
        std::atomic<bool> bypass { false };
        juce::MidiBuffer emptyMidi;
    };

    struct SendSlot
    {
        juce::String busName;
        int busIndex = -1;
        float amount = 0.0f;
    };

    struct Bus
    {
        juce::String name;
        juce::AudioBuffer<float> buffer;
        juce::AudioBuffer<float> effectsScratch;
        std::vector<std::unique_ptr<EffectSlot>> effects;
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

    MixEngine() = default;
    ~MixEngine() override;

    bool open(const Config& config, juce::String& error);
    // Release the audio device but keep plugins/tracks resident: the next Play
    // only re-opens the device instead of rebuilding the whole sidecar.
    bool openDevice(juce::String& error);
    void releaseDevice();
    bool deviceRunning() const { return running; }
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
    void clearTracks();
    int trackCount() const { return (int) tracks.size(); }
    MixTrackInfo trackInfo(int index) const;
    float trackPeak(int index) const;
    void setTrackGain(int index, float gain);
    void setTrackPan(int index, float pan);
    void setTrackMute(int index, bool mute);
    void setNotes(int index,
                  std::vector<MixNote> notes,
                  std::vector<MixPerfEvent> perfEvents = {});
    MixTrackMixInfo trackMixInfo(int index) const;

    int addBus(const juce::String& name,
               float gain = 1.0f,
               float pan = 0.0f,
               bool mute = false);
    void clearBuses();
    int busCount() const { return (int) buses.size(); }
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
    juce::AudioPluginInstance* findPlugin(const juce::String& target,
                                          int trackIndex,
                                          int fxIndex,
                                          juce::String* outName = nullptr,
                                          juce::String* outPath = nullptr) const;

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
    int xrunCount() const;
    int outputLatencySamples() const;
    float inputPeak() const { return inputPeakValue.load(); }
    float masterPeak() const { return masterPeakValue.load(); }
    float masterPeakL() const { return masterMeterL.load(); }
    float masterPeakR() const { return masterMeterR.load(); }
    juce::Array<double> availableSampleRates() const;
    juce::Array<int> availableBufferSizes() const;

private:
    struct Track
    {
        juce::String name;
        std::unique_ptr<juce::AudioPluginInstance> plugin;
        std::unique_ptr<SF2Synth> sf2;
        std::unique_ptr<juce::AudioBuffer<float>> audio;
        juce::AudioBuffer<float> buffer;
        juce::AudioBuffer<float> effectsScratch;
        juce::MidiBuffer midi;
        std::vector<MixTimedEvent> events;
        size_t eventCursor = 0;
        std::vector<MixNote> notes;
        std::vector<std::unique_ptr<EffectSlot>> effects;
        std::atomic<float> peak { 0.0f };
        std::atomic<float> gain { 1.0f };
        std::atomic<float> pan { 0.0f };
        std::atomic<bool> mute { false };
        std::atomic<bool> testPattern { false };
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
        mutable juce::SpinLock eventsLock;
        mutable juce::SpinLock mixLock;
    };

    void prepareTracks(double sampleRate, int blockSize);
    void releaseTracks();
    void buildTestPattern(Track& track, double sampleRate);
    void renderBlock(juce::AudioBuffer<float>& buffer, int numSamples);
    void mixMetronome(juce::AudioBuffer<float>& buffer, int numSamples, bool isPlaying);
    void releaseActiveNotes();
    void resetEventCursorsTo(int64_t sample);
    static void processEffects(const std::vector<std::unique_ptr<EffectSlot>>& effects,
                               juce::AudioBuffer<float>& buffer);
    void resolveTrackRouting(Track& track);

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

    bool running = false;
    double preparedSampleRate = 0.0;
    int preparedBlockSize = 0;
    std::vector<std::unique_ptr<Track>> tracks;
    std::vector<std::unique_ptr<Bus>> buses;
    std::vector<std::unique_ptr<EffectSlot>> masterEffects;
    juce::AudioBuffer<float> masterFxScratch;
    MixAutomation masterAutomation;
    mutable juce::SpinLock masterMixLock;
    mutable juce::CriticalSection effectsLock;

    juce::TimeSliceThread recordThread { "tsov-record" };
    std::unique_ptr<juce::AudioFormatWriter::ThreadedWriter> recordWriter;
    juce::AudioBuffer<float> recordBuffer;
    std::atomic<bool> recording { false };
    std::atomic<int64_t> recordFrames { 0 };
    std::atomic<int> recordDropouts { 0 };
    int recordChannels = 0;
};
} // namespace tsov
