#pragma once

#include <juce_dsp/juce_dsp.h>

#include <array>
#include <atomic>
#include <memory>
#include <vector>

namespace tsov
{
class BuiltinEffect final
{
public:
    explicit BuiltinEffect(const juce::String& kind);
    ~BuiltinEffect() = default;

    BuiltinEffect(const BuiltinEffect&) = delete;
    BuiltinEffect& operator=(const BuiltinEffect&) = delete;

    static bool isSupportedKind(const juce::String& kind);

    const juce::String& getKind() const noexcept { return kindName; }

    // Called from the message/control thread. Values are clamped to the
    // parameter contract in tsov/host/params.py before being published.
    void setParams(const juce::var& params);

    void prepare(double newSampleRate, int newBlockSize);
    void reset();

    // Audio-thread entry point. No heap allocation and no blocking locks.
    void process(juce::AudioBuffer<float>& buffer);

private:
    enum class Kind
    {
        reverb,
        delay,
        compressor,
        chorus,
        distortion,
        gain,
        highpass,
        lowpass,
        limiter,
        brickwall,
        phaser,
        unknown
    };

    static Kind parseKind(const juce::String& kind);

    void setDefaultParams();
    void applyPendingParams() noexcept;
    void updateFilterCoefficients() noexcept;

    void processReverb(juce::AudioBuffer<float>& buffer);
    void processDelay(juce::AudioBuffer<float>& buffer);
    void processCompressor(juce::AudioBuffer<float>& buffer);
    void processChorus(juce::AudioBuffer<float>& buffer);
    void processDistortion(juce::AudioBuffer<float>& buffer);
    void processGain(juce::AudioBuffer<float>& buffer);
    void processFilter(juce::AudioBuffer<float>& buffer);
    void processLimiter(juce::AudioBuffer<float>& buffer);
    void processPhaser(juce::AudioBuffer<float>& buffer);

    using DelayLine = juce::dsp::DelayLine<
        float,
        juce::dsp::DelayLineInterpolationTypes::Linear>;

    static constexpr int maxChannels = 2;
    static constexpr int maxParams = 6;

    Kind kind = Kind::unknown;
    juce::String kindName;
    std::array<std::atomic<float>, maxParams> params;
    std::atomic<bool> paramsDirty { true };

    double sampleRate = 48000.0;
    int blockSize = 0;

    juce::Reverb reverb;
    DelayLine delayLine;
    std::array<float, maxChannels> delayFeedback {};
    juce::dsp::Compressor<float> compressor;
    juce::dsp::Chorus<float> chorus;
    juce::dsp::Gain<float> gainProcessor;
    std::array<juce::dsp::IIR::Filter<float>, maxChannels> filters;
    juce::dsp::Limiter<float> limiter;
    // P136: brickwall uses dedicated zero-makeup 4x oversampled lookahead true-peak limiting
    // instead of juce::dsp::Limiter (+3.75 dB / -thresholddB auto makeup gain).
    std::unique_ptr<juce::dsp::Oversampling<float>> brickwallOversampling;
    std::vector<float> brickwallDelayL;
    std::vector<float> brickwallDelayR;
    std::vector<int> brickwallMinDequeIdx;
    std::vector<float> brickwallMinDequeVal;
    int brickwallDelayLength = 1;
    int brickwallWritePos = 0;
    int brickwallSampleCounter = 0;
    int brickwallDequeHead = 0;
    int brickwallDequeTail = 0;
    float brickwallEnvGain = 1.0f;
    float brickwallCeilingLinear = 1.0f;
    float brickwallReleaseCoeff = 0.999f;
    juce::dsp::Phaser<float> phaser;

    float distortionDrive = juce::Decibels::decibelsToGain(25.0f);
};
} // namespace tsov
