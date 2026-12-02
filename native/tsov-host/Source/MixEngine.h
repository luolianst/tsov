#pragma once

#include <juce_audio_devices/juce_audio_devices.h>
#include <juce_audio_formats/juce_audio_formats.h>
#include <juce_audio_processors/juce_audio_processors.h>

#include "SF2Synth.h"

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

// Multi-track real-time engine used by the v0.2 live path.
// One AudioIODeviceCallback owns all instrument tracks and a simple
// track -> master mix bus. MIDI events are scheduled sample-accurately.
class MixEngine final : public juce::AudioIODeviceCallback
{
public:
    struct EffectSlot
    {
        juce::String name;
        juce::String pluginPath;
        std::unique_ptr<juce::AudioPluginInstance> plugin;
        std::atomic<bool> bypass { false };
        juce::MidiBuffer emptyMidi;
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
    void setNotes(int index, std::vector<MixNote> notes);

    bool addTrackEffect(int trackIndex,
                        std::unique_ptr<juce::AudioPluginInstance> plugin,
                        const juce::String& name,
                        const juce::String& pluginPath,
                        bool bypass = false);
    bool addMasterEffect(std::unique_ptr<juce::AudioPluginInstance> plugin,
                         const juce::String& name,
                         const juce::String& pluginPath,
                         bool bypass = false);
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
    void seek(int64_t sample);
    void setLoop(int64_t startSample, int64_t endSample);
    void clearLoop();
    int64_t loopStartSamples() const { return loopStart.load(); }
    int64_t loopEndSamples() const { return loopEnd.load(); }
    void stop();
    bool isPlaying() const { return playing.load(); }
    int64_t playheadSamples() const { return playhead.load(); }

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
        int noteOffset = 0;
        mutable juce::SpinLock eventsLock;
    };

    void prepareTracks(double sampleRate, int blockSize);
    void releaseTracks();
    void buildTestPattern(Track& track, double sampleRate);
    void renderBlock(juce::AudioBuffer<float>& buffer, int numSamples);
    void resetEventCursorsTo(int64_t sample);
    static void processEffects(const std::vector<std::unique_ptr<EffectSlot>>& effects,
                               juce::AudioBuffer<float>& buffer);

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

    bool running = false;
    double preparedSampleRate = 0.0;
    int preparedBlockSize = 0;
    std::vector<std::unique_ptr<Track>> tracks;
    std::vector<std::unique_ptr<EffectSlot>> masterEffects;
    juce::AudioBuffer<float> masterFxScratch;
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
