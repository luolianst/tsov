#include "BuiltinEffect.h"

#include <algorithm>
#include <cmath>

namespace
{
bool isNumeric(const juce::var& value)
{
    return value.isInt() || value.isInt64() || value.isDouble();
}

float numberFromVar(const juce::var& value)
{
    return isNumeric(value) ? (float) (double) value : 0.0f;
}

void setAtomicIfPresent(juce::DynamicObject& object,
                        const char* key,
                        std::atomic<float>& destination,
                        float minimum,
                        float maximum)
{
    if (! object.hasProperty(juce::Identifier(key)))
        return;

    const auto value = object.getProperty(juce::Identifier(key));
    if (isNumeric(value))
    {
        const auto numericValue = numberFromVar(value);
        if (std::isfinite(numericValue))
            destination.store(juce::jlimit(minimum, maximum, numericValue),
                              std::memory_order_relaxed);
    }
}
} // namespace

namespace tsov
{
BuiltinEffect::BuiltinEffect(const juce::String& newKind)
    : kind(parseKind(newKind)),
      kindName(newKind.toLowerCase())
{
    for (auto& value : params)
        value.store(0.0f, std::memory_order_relaxed);
    setDefaultParams();
}

BuiltinEffect::Kind BuiltinEffect::parseKind(const juce::String& kind)
{
    const auto normalised = kind.toLowerCase();
    if (normalised == "reverb") return Kind::reverb;
    if (normalised == "delay") return Kind::delay;
    if (normalised == "compressor") return Kind::compressor;
    if (normalised == "chorus") return Kind::chorus;
    if (normalised == "distortion") return Kind::distortion;
    if (normalised == "gain") return Kind::gain;
    if (normalised == "highpass") return Kind::highpass;
    if (normalised == "lowpass") return Kind::lowpass;
    if (normalised == "limiter") return Kind::limiter;
    if (normalised == "brickwall") return Kind::brickwall;
    if (normalised == "phaser") return Kind::phaser;
    return Kind::unknown;
}

bool BuiltinEffect::isSupportedKind(const juce::String& kind)
{
    return parseKind(kind) != Kind::unknown;
}

void BuiltinEffect::setDefaultParams()
{
    switch (kind)
    {
        case Kind::reverb:
            params[0] = 0.5f;
            params[1] = 0.5f;
            params[2] = 0.33f;
            params[3] = 0.4f;
            params[4] = 1.0f;
            params[5] = 0.0f;
            break;
        case Kind::delay:
            params[0] = 0.5f;
            params[1] = 0.0f;
            params[2] = 0.5f;
            break;
        case Kind::compressor:
            params[0] = 0.0f;
            params[1] = 1.0f;
            params[2] = 1.0f;
            params[3] = 100.0f;
            break;
        case Kind::chorus:
            params[0] = 1.0f;
            params[1] = 0.25f;
            params[2] = 7.0f;
            params[3] = 0.0f;
            params[4] = 0.5f;
            break;
        case Kind::distortion:
            params[0] = 25.0f;
            break;
        case Kind::gain:
            params[0] = 0.0f;
            break;
        case Kind::highpass:
        case Kind::lowpass:
            params[0] = 50.0f;
            break;
        case Kind::limiter:
            params[0] = -10.0f;
            params[1] = 100.0f;
            break;
        case Kind::brickwall:
            params[0] = 0.0f;
            params[1] = 100.0f;
            break;
        case Kind::phaser:
            params[0] = 1.0f;
            params[1] = 0.5f;
            params[2] = 1300.0f;
            params[3] = 0.0f;
            params[4] = 0.5f;
            break;
        case Kind::unknown:
            break;
    }
}

void BuiltinEffect::setParams(const juce::var& newParams)
{
    auto* object = newParams.getDynamicObject();
    if (object == nullptr)
        return;

    switch (kind)
    {
        case Kind::reverb:
            setAtomicIfPresent(*object, "room_size", params[0], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "damping", params[1], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "wet_level", params[2], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "dry_level", params[3], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "width", params[4], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "freeze_mode", params[5], 0.0f, 1.0f);
            break;
        case Kind::delay:
            setAtomicIfPresent(*object, "delay_seconds", params[0], 0.0f, 10.0f);
            setAtomicIfPresent(*object, "feedback", params[1], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "mix", params[2], 0.0f, 1.0f);
            break;
        case Kind::compressor:
            setAtomicIfPresent(*object, "threshold_db", params[0], -60.0f, 0.0f);
            setAtomicIfPresent(*object, "ratio", params[1], 1.0f, 20.0f);
            setAtomicIfPresent(*object, "attack_ms", params[2], 0.1f, 100.0f);
            setAtomicIfPresent(*object, "release_ms", params[3], 5.0f, 2000.0f);
            break;
        case Kind::chorus:
            setAtomicIfPresent(*object, "rate_hz", params[0], 0.0f, 20.0f);
            setAtomicIfPresent(*object, "depth", params[1], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "centre_delay_ms", params[2], 0.0f, 50.0f);
            setAtomicIfPresent(*object, "feedback", params[3], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "mix", params[4], 0.0f, 1.0f);
            break;
        case Kind::distortion:
            setAtomicIfPresent(*object, "drive_db", params[0], 0.0f, 60.0f);
            break;
        case Kind::gain:
            setAtomicIfPresent(*object, "gain_db", params[0], -60.0f, 24.0f);
            break;
        case Kind::highpass:
        case Kind::lowpass:
            setAtomicIfPresent(*object, "cutoff_frequency_hz", params[0], 10.0f, 20000.0f);
            break;
        case Kind::limiter:
            setAtomicIfPresent(*object, "threshold_db", params[0], -60.0f, 0.0f);
            setAtomicIfPresent(*object, "release_ms", params[1], 0.1f, 5000.0f);
            break;
        case Kind::brickwall:
            setAtomicIfPresent(*object, "ceiling_db", params[0], -60.0f, 0.0f);
            setAtomicIfPresent(*object, "release_ms", params[1], 0.1f, 5000.0f);
            break;
        case Kind::phaser:
            setAtomicIfPresent(*object, "rate_hz", params[0], 0.0f, 10.0f);
            setAtomicIfPresent(*object, "depth", params[1], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "centre_frequency_hz", params[2], 20.0f, 20000.0f);
            setAtomicIfPresent(*object, "feedback", params[3], 0.0f, 1.0f);
            setAtomicIfPresent(*object, "mix", params[4], 0.0f, 1.0f);
            break;
        case Kind::unknown:
            return;
    }

    paramsDirty.store(true, std::memory_order_release);
}

void BuiltinEffect::prepare(double newSampleRate, int newBlockSize)
{
    sampleRate = newSampleRate > 0.0 ? newSampleRate : 48000.0;
    blockSize = juce::jmax(1, newBlockSize);

    const juce::dsp::ProcessSpec spec {
        sampleRate,
        (juce::uint32) blockSize,
        (juce::uint32) maxChannels
    };

    switch (kind)
    {
        case Kind::reverb:
            reverb.setSampleRate(sampleRate);
            reverb.reset();
            break;
        case Kind::delay:
        {
            const auto maxDelaySamples = (int) std::ceil(sampleRate * 10.0) + 2;
            delayLine.setMaximumDelayInSamples(maxDelaySamples);
            delayLine.prepare(spec);
            delayLine.setDelay((float) (sampleRate * 0.5));
            delayFeedback.fill(0.0f);
            break;
        }
        case Kind::compressor:
            compressor.prepare(spec);
            break;
        case Kind::chorus:
            chorus.prepare(spec);
            break;
        case Kind::gain:
            gainProcessor.setRampDurationSeconds(0.02);
            gainProcessor.prepare(spec);
            break;
        case Kind::highpass:
        case Kind::lowpass:
        {
            const auto cutoff = (float) juce::jlimit(
                10.0, juce::jmax(10.0, sampleRate * 0.49), 50.0);
            auto coefficients = kind == Kind::highpass
                ? juce::dsp::IIR::Coefficients<float>::makeHighPass(sampleRate, cutoff)
                : juce::dsp::IIR::Coefficients<float>::makeLowPass(sampleRate, cutoff);
            filters[0].coefficients = coefficients;
            filters[1].coefficients = coefficients;
            filters[0].prepare(spec);
            filters[1].prepare(spec);
            break;
        }
        case Kind::limiter:
            limiter.prepare(spec);
            break;
        case Kind::brickwall:
        {
            brickwallOversampling = std::make_unique<juce::dsp::Oversampling<float>>(
                (size_t) maxChannels,
                2, // 4x oversampling
                juce::dsp::Oversampling<float>::filterHalfBandFIREquiripple,
                true);
            brickwallOversampling->initProcessing((size_t) blockSize);
            const auto osRate = sampleRate * 4.0;
            brickwallDelayLength = juce::jmax(1, (int) std::llround(osRate * 0.0015)); // 1.5 ms lookahead
            const auto ringSize = (size_t) brickwallDelayLength;
            brickwallDelayL.assign(ringSize, 0.0f);
            brickwallDelayR.assign(ringSize, 0.0f);
            brickwallMinDequeIdx.assign(ringSize + 2, 0);
            brickwallMinDequeVal.assign(ringSize + 2, 1.0f);
            brickwallWritePos = 0;
            brickwallSampleCounter = 0;
            brickwallDequeHead = 0;
            brickwallDequeTail = 0;
            brickwallEnvGain = 1.0f;
            break;
        }
        case Kind::phaser:
            phaser.prepare(spec);
            break;
        case Kind::distortion:
        case Kind::unknown:
            break;
    }

    applyPendingParams();
}

void BuiltinEffect::reset()
{
    switch (kind)
    {
        case Kind::reverb:
            reverb.reset();
            break;
        case Kind::delay:
            delayLine.reset();
            delayFeedback.fill(0.0f);
            break;
        case Kind::compressor:
            compressor.reset();
            break;
        case Kind::chorus:
            chorus.reset();
            break;
        case Kind::gain:
            gainProcessor.reset();
            break;
        case Kind::highpass:
        case Kind::lowpass:
            filters[0].reset();
            filters[1].reset();
            break;
        case Kind::limiter:
            limiter.reset();
            break;
        case Kind::brickwall:
            if (brickwallOversampling != nullptr)
                brickwallOversampling->reset();
            std::fill(brickwallDelayL.begin(), brickwallDelayL.end(), 0.0f);
            std::fill(brickwallDelayR.begin(), brickwallDelayR.end(), 0.0f);
            brickwallWritePos = 0;
            brickwallSampleCounter = 0;
            brickwallDequeHead = 0;
            brickwallDequeTail = 0;
            brickwallEnvGain = 1.0f;
            break;
        case Kind::phaser:
            phaser.reset();
            break;
        case Kind::distortion:
        case Kind::unknown:
            break;
    }
    paramsDirty.store(true, std::memory_order_release);
}

void BuiltinEffect::updateFilterCoefficients() noexcept
{
    const auto cutoff = (float) juce::jlimit(
        10.0, juce::jmax(10.0, sampleRate * 0.49), (double) params[0].load(std::memory_order_relaxed));
    const auto coefficients = kind == Kind::highpass
        ? juce::dsp::IIR::ArrayCoefficients<float>::makeHighPass(sampleRate, cutoff)
        : juce::dsp::IIR::ArrayCoefficients<float>::makeLowPass(sampleRate, cutoff);

    // makeHighPass/makeLowPass return b0,b1,b2,a0,a1,a2. IIR::Filter stores
    // five normalized coefficients. The coefficient storage was allocated in
    // prepare(), so this in-place update is safe on the audio thread.
    auto& destination = filters[0].coefficients->coefficients;
    if (destination.size() != 5)
        return;

    const auto inverseA0 = 1.0f / coefficients[3];
    auto* raw = destination.getRawDataPointer();
    raw[0] = coefficients[0] * inverseA0;
    raw[1] = coefficients[1] * inverseA0;
    raw[2] = coefficients[2] * inverseA0;
    raw[3] = coefficients[4] * inverseA0;
    raw[4] = coefficients[5] * inverseA0;
}

void BuiltinEffect::applyPendingParams() noexcept
{
    if (! paramsDirty.exchange(false, std::memory_order_acq_rel))
        return;

    const auto p0 = params[0].load(std::memory_order_relaxed);
    const auto p1 = params[1].load(std::memory_order_relaxed);
    const auto p2 = params[2].load(std::memory_order_relaxed);
    const auto p3 = params[3].load(std::memory_order_relaxed);
    const auto p4 = params[4].load(std::memory_order_relaxed);
    const auto p5 = params[5].load(std::memory_order_relaxed);

    switch (kind)
    {
        case Kind::reverb:
        {
            juce::Reverb::Parameters parameters;
            parameters.roomSize = p0;
            parameters.damping = p1;
            parameters.wetLevel = p2;
            parameters.dryLevel = p3;
            parameters.width = p4;
            parameters.freezeMode = p5;
            reverb.setParameters(parameters);
            break;
        }
        case Kind::delay:
            delayLine.setDelay((float) (sampleRate * juce::jlimit(0.0, 10.0, (double) p0)));
            break;
        case Kind::compressor:
            compressor.setThreshold(p0);
            compressor.setRatio(p1);
            compressor.setAttack(p2);
            compressor.setRelease(p3);
            break;
        case Kind::chorus:
            chorus.setRate(p0);
            chorus.setDepth(p1);
            chorus.setCentreDelay(p2);
            chorus.setFeedback(p3);
            chorus.setMix(p4);
            break;
        case Kind::distortion:
            distortionDrive = juce::Decibels::decibelsToGain(p0);
            break;
        case Kind::gain:
            gainProcessor.setGainDecibels(p0);
            break;
        case Kind::highpass:
        case Kind::lowpass:
            updateFilterCoefficients();
            break;
        case Kind::limiter:
            limiter.setThreshold(p0);
            limiter.setRelease(p1);
            break;
        case Kind::brickwall:
        {
            const auto ceilingDb = juce::jlimit(-60.0f, 0.0f, p0);
            const auto releaseMs = juce::jlimit(0.1f, 5000.0f, p1);
            brickwallCeilingLinear = juce::Decibels::decibelsToGain(ceilingDb);
            const auto osRate = juce::jmax(1.0, sampleRate * 4.0);
            const auto releaseSamples = osRate * ((double) releaseMs * 0.001);
            brickwallReleaseCoeff = (float) std::exp(-1.0 / juce::jmax(1.0, releaseSamples));
            break;
        }
        case Kind::phaser:
            phaser.setRate(p0);
            phaser.setDepth(p1);
            phaser.setCentreFrequency((float) juce::jlimit(
                20.0,
                juce::jmax(20.0, sampleRate * 0.49),
                (double) p2));
            phaser.setFeedback(p3);
            phaser.setMix(p4);
            break;
        case Kind::unknown:
            break;
    }
}

void BuiltinEffect::processReverb(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    const auto numSamples = buffer.getNumSamples();
    if (channels <= 0)
        return;

    if (channels > 1)
        reverb.processStereo(buffer.getWritePointer(0), buffer.getWritePointer(1), numSamples);
    else
        reverb.processMono(buffer.getWritePointer(0), numSamples);
}

void BuiltinEffect::processDelay(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    const auto numSamples = buffer.getNumSamples();
    const auto feedback = params[1].load(std::memory_order_relaxed);
    const auto mix = params[2].load(std::memory_order_relaxed);
    const auto dry = 1.0f - mix;

    for (int channel = 0; channel < channels; ++channel)
    {
        auto* samples = buffer.getWritePointer(channel);
        for (int i = 0; i < numSamples; ++i)
        {
            const auto input = samples[i];
            delayLine.pushSample(channel, input + delayFeedback[(size_t) channel]);
            const auto delayed = delayLine.popSample(channel);
            delayFeedback[(size_t) channel] = delayed * feedback;
            samples[i] = dry * input + mix * delayed;
        }
    }
}

void BuiltinEffect::processCompressor(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    if (channels <= 0)
        return;

    auto block = juce::dsp::AudioBlock<float>(buffer).getSubsetChannelBlock(0, (size_t) channels);
    juce::dsp::ProcessContextReplacing<float> context(block);
    compressor.process(context);
}

void BuiltinEffect::processChorus(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    if (channels <= 0)
        return;

    auto block = juce::dsp::AudioBlock<float>(buffer).getSubsetChannelBlock(0, (size_t) channels);
    juce::dsp::ProcessContextReplacing<float> context(block);
    chorus.process(context);
}

void BuiltinEffect::processDistortion(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    for (int channel = 0; channel < channels; ++channel)
    {
        auto* samples = buffer.getWritePointer(channel);
        for (int i = 0; i < buffer.getNumSamples(); ++i)
            samples[i] = std::tanh(samples[i] * distortionDrive);
    }
}

void BuiltinEffect::processGain(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    if (channels <= 0)
        return;

    auto block = juce::dsp::AudioBlock<float>(buffer).getSubsetChannelBlock(0, (size_t) channels);
    juce::dsp::ProcessContextReplacing<float> context(block);
    gainProcessor.process(context);
}

void BuiltinEffect::processFilter(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    for (int channel = 0; channel < channels; ++channel)
    {
        float* channelData[] = { buffer.getWritePointer(channel) };
        juce::dsp::AudioBlock<float> block(channelData, 1, (size_t) buffer.getNumSamples());
        juce::dsp::ProcessContextReplacing<float> context(block);
        filters[(size_t) channel].process(context);
    }
}

void BuiltinEffect::processLimiter(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    const auto numSamples = buffer.getNumSamples();
    if (channels <= 0 || numSamples <= 0)
        return;

    auto block = juce::dsp::AudioBlock<float>(buffer).getSubsetChannelBlock(0, (size_t) channels);
    if (kind == Kind::limiter)
    {
        juce::dsp::ProcessContextReplacing<float> context(block);
        limiter.process(context);
        return;
    }

    const auto ceiling = brickwallCeilingLinear;
    const auto releaseCoeff = brickwallReleaseCoeff;
    const auto delayLen = brickwallDelayLength;
    if (brickwallOversampling == nullptr || delayLen <= 0)
    {
        for (int ch = 0; ch < channels; ++ch)
        {
            auto* data = buffer.getWritePointer(ch);
            for (int i = 0; i < numSamples; ++i)
                data[i] = juce::jlimit(-ceiling, ceiling, data[i]);
        }
        return;
    }

    auto osBlock = brickwallOversampling->processSamplesUp(block);
    const auto osSamples = (int) osBlock.getNumSamples();
    auto* osL = osBlock.getChannelPointer(0);
    auto* osR = channels > 1 ? osBlock.getChannelPointer(1) : nullptr;
    const auto dequeCap = (int) brickwallMinDequeIdx.size();

    for (int i = 0; i < osSamples; ++i)
    {
        const auto inL = osL[i];
        const auto inR = osR != nullptr ? osR[i] : inL;
        const auto absPeak = juce::jmax(std::abs(inL), std::abs(inR));
        const auto requiredGain = absPeak > ceiling ? (ceiling / absPeak) : 1.0f;

        // Sliding window minimum over lookahead delayLen prevents overshoot with zero heap alloc.
        const auto curIdx = brickwallSampleCounter++;
        while (brickwallDequeHead != brickwallDequeTail
               && brickwallMinDequeIdx[(size_t) brickwallDequeHead] <= curIdx - delayLen)
        {
            brickwallDequeHead = (brickwallDequeHead + 1) % dequeCap;
        }
        while (brickwallDequeHead != brickwallDequeTail)
        {
            const auto prevTail = (brickwallDequeTail - 1 + dequeCap) % dequeCap;
            if (brickwallMinDequeVal[(size_t) prevTail] >= requiredGain)
                brickwallDequeTail = prevTail;
            else
                break;
        }
        brickwallMinDequeIdx[(size_t) brickwallDequeTail] = curIdx;
        brickwallMinDequeVal[(size_t) brickwallDequeTail] = requiredGain;
        brickwallDequeTail = (brickwallDequeTail + 1) % dequeCap;

        const auto targetGain = brickwallMinDequeVal[(size_t) brickwallDequeHead];
        if (targetGain < brickwallEnvGain)
            brickwallEnvGain = targetGain;
        else
            brickwallEnvGain = targetGain + releaseCoeff * (brickwallEnvGain - targetGain);

        const auto outL = brickwallDelayL[(size_t) brickwallWritePos] * brickwallEnvGain;
        const auto outR = brickwallDelayR[(size_t) brickwallWritePos] * brickwallEnvGain;
        brickwallDelayL[(size_t) brickwallWritePos] = inL;
        brickwallDelayR[(size_t) brickwallWritePos] = inR;
        brickwallWritePos = (brickwallWritePos + 1) % delayLen;

        osL[i] = juce::jlimit(-ceiling, ceiling, outL);
        if (osR != nullptr)
            osR[i] = juce::jlimit(-ceiling, ceiling, outR);
    }

    brickwallOversampling->processSamplesDown(block);
    // Clamp tiny half-band reconstruction overshoot so sample peak stays <= ceiling_db.
    for (int ch = 0; ch < channels; ++ch)
    {
        auto* data = buffer.getWritePointer(ch);
        for (int i = 0; i < numSamples; ++i)
            data[i] = juce::jlimit(-ceiling, ceiling, data[i]);
    }
}

void BuiltinEffect::processPhaser(juce::AudioBuffer<float>& buffer)
{
    const auto channels = juce::jmin(maxChannels, buffer.getNumChannels());
    if (channels <= 0)
        return;

    auto block = juce::dsp::AudioBlock<float>(buffer).getSubsetChannelBlock(0, (size_t) channels);
    juce::dsp::ProcessContextReplacing<float> context(block);
    phaser.process(context);
}

void BuiltinEffect::process(juce::AudioBuffer<float>& buffer)
{
    applyPendingParams();

    if (buffer.getNumChannels() <= 0 || buffer.getNumSamples() <= 0)
        return;

    switch (kind)
    {
        case Kind::reverb:
            processReverb(buffer);
            break;
        case Kind::delay:
            processDelay(buffer);
            break;
        case Kind::compressor:
            processCompressor(buffer);
            break;
        case Kind::chorus:
            processChorus(buffer);
            break;
        case Kind::distortion:
            processDistortion(buffer);
            break;
        case Kind::gain:
            processGain(buffer);
            break;
        case Kind::highpass:
        case Kind::lowpass:
            processFilter(buffer);
            break;
        case Kind::limiter:
        case Kind::brickwall:
            processLimiter(buffer);
            break;
        case Kind::phaser:
            processPhaser(buffer);
            break;
        case Kind::unknown:
            break;
    }
}
} // namespace tsov
