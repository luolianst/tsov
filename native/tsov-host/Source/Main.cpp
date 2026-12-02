#include "AudioEngine.h"
#include "BuiltinEffect.h"
#include "MixEngine.h"
#include "PluginHost.h"

#include <juce_audio_processors/juce_audio_processors.h>
#include <juce_audio_utils/juce_audio_utils.h>
#include <juce_gui_basics/juce_gui_basics.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <cstdlib>
#include <exception>
#include <functional>
#include <iostream>
#include <memory>
#include <string>
#include <thread>
#include <chrono>
#include <vector>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

namespace
{
void line(const juce::String& text)
{
    std::cout << text << std::endl;
}

struct MixEffectSpec
{
    juce::String type { "vst3" };
    juce::String name;
    juce::String plugin;
    juce::String state;
    juce::String kind;
    juce::var params;
    bool bypass = false;
};

struct MixTrackSpec
{
    juce::String type { "vst3" };
    juce::String name;
    juce::String plugin;
    juce::String state;
    juce::String soundfont;
    juce::String audio;
    juce::String bus { "master" };
    int bank = 0;
    int program = 0;
    double gain = 0.55;
    double pan = 0.0;
    int note = 60;
    juce::var params;
    std::vector<MixEffectSpec> effects;
};

struct MixBusSpec
{
    juce::String name;
    double gain = 1.0;
    double pan = 0.0;
    bool mute = false;
    std::vector<MixEffectSpec> effects;
};

juce::File resolveMixPath(const juce::File& base, const juce::String& path, bool fileOnly)
{
    if (path.isEmpty())
        return {};
    juce::File direct(path);
    const auto exists = fileOnly ? direct.existsAsFile() : direct.exists();
    if (juce::File::isAbsolutePath(path) || exists)
        return direct;
    auto relative = base.getChildFile(path);
    if (fileOnly ? relative.existsAsFile() : relative.exists())
        return relative;
    return direct;
}

bool loadMixManifest(const juce::File& file,
                     std::vector<MixTrackSpec>& specs,
                     std::vector<MixBusSpec>& busSpecs,
                     std::vector<MixEffectSpec>& masterEffects,
                     juce::String& error,
                     bool allowEmpty = false)
{
    if (! file.existsAsFile())
    {
        error = "manifest not found: " + file.getFullPathName();
        return false;
    }

    const auto parsed = juce::JSON::parse(file.loadFileAsString());
    const auto base = file.getParentDirectory();
    auto tracksValue = parsed;
    auto busesValue = juce::var();
    auto masterEffectsValue = juce::var();

    if (auto* object = parsed.getDynamicObject())
    {
        tracksValue = object->getProperty("tracks");
        busesValue = object->getProperty("buses");
        masterEffectsValue = object->getProperty("master_effects");
    }

    auto* array = tracksValue.getArray();
    if (array == nullptr)
    {
        error = "manifest must be a JSON array or an object with a tracks array";
        return false;
    }

    specs.clear();
    busSpecs.clear();
    masterEffects.clear();

    auto parseEffects = [&base](const juce::var& value,
                                std::vector<MixEffectSpec>& destination,
                                const juce::String& context,
                                juce::String& parseError) -> bool
    {
        if (value.isVoid())
            return true;

        auto* effects = value.getArray();
        if (effects == nullptr)
        {
            parseError = context + " must be an array";
            return false;
        }

        for (int effectIndex = 0; effectIndex < effects->size(); ++effectIndex)
        {
            auto* object = (*effects)[effectIndex].getDynamicObject();
            if (object == nullptr)
            {
                parseError = context + "[" + juce::String(effectIndex) + "] must be an object";
                return false;
            }

            MixEffectSpec effect;
            effect.type = object->getProperty("type").toString().toLowerCase();
            if (effect.type.isEmpty())
                effect.type = "vst3";
            if (effect.type != "vst3" && effect.type != "builtin")
            {
                parseError = context + "[" + juce::String(effectIndex)
                           + "] unsupported effect type: " + effect.type;
                return false;
            }

            if (effect.type == "builtin")
            {
                effect.kind = object->getProperty("kind").toString().toLowerCase();
                if (! tsov::BuiltinEffect::isSupportedKind(effect.kind))
                {
                    parseError = context + "[" + juce::String(effectIndex)
                               + "] unsupported builtin kind: " + effect.kind;
                    return false;
                }
            }
            else
            {
                effect.plugin = resolveMixPath(base,
                                               object->getProperty("plugin").toString(),
                                               false).getFullPathName();
                if (effect.plugin.isEmpty())
                {
                    parseError = context + "[" + juce::String(effectIndex) + "] has no plugin";
                    return false;
                }
                effect.state = resolveMixPath(base,
                                              object->getProperty("state").toString(),
                                              true).getFullPathName();
            }
            effect.name = object->getProperty("name").toString();
            if (effect.name.isEmpty())
                effect.name = effect.type == "builtin"
                            ? effect.kind + "-" + juce::String(effectIndex + 1)
                            : "fx-" + juce::String(effectIndex + 1);
            effect.bypass = object->hasProperty("bypass")
                          ? (bool) object->getProperty("bypass")
                          : false;
            if (object->hasProperty("params"))
            {
                effect.params = object->getProperty("params");
                if (effect.params.getDynamicObject() == nullptr)
                {
                    parseError = context + "[" + juce::String(effectIndex) + "].params must be an object";
                    return false;
                }
            }

            destination.push_back(std::move(effect));
        }
        return true;
    };

    int index = 0;
    for (const auto& item : *array)
    {
        auto* object = item.getDynamicObject();
        if (object == nullptr)
        {
            error = "manifest item " + juce::String(index) + " is not an object";
            return false;
        }

        MixTrackSpec spec;
        spec.type = object->getProperty("type").toString().toLowerCase();
        if (spec.type.isEmpty())
            spec.type = "vst3";
        if (spec.type == "sf2")
        {
            spec.soundfont = resolveMixPath(base, object->getProperty("soundfont").toString(), true).getFullPathName();
            if (spec.soundfont.isEmpty())
            {
                error = "manifest item " + juce::String(index) + " has no soundfont";
                return false;
            }
            spec.bank = object->hasProperty("bank") ? (int) object->getProperty("bank") : 0;
            spec.program = object->hasProperty("program") ? (int) object->getProperty("program") : 0;
        }
        else if (spec.type == "audio")
        {
            spec.audio = resolveMixPath(base, object->getProperty("path").toString(), true).getFullPathName();
            if (spec.audio.isEmpty())
            {
                error = "manifest item " + juce::String(index) + " has no audio path";
                return false;
            }
        }
        else
        {
            spec.plugin = resolveMixPath(base, object->getProperty("plugin").toString(), false).getFullPathName();
            if (spec.plugin.isEmpty())
            {
                error = "manifest item " + juce::String(index) + " has no plugin";
                return false;
            }
            spec.state = resolveMixPath(base, object->getProperty("state").toString(), true).getFullPathName();
        }
        spec.name = object->getProperty("name").toString();
        if (spec.name.isEmpty())
            spec.name = "track-" + juce::String(index + 1);
        if (object->hasProperty("gain"))
            spec.gain = (double) object->getProperty("gain");
        if (object->hasProperty("pan"))
            spec.pan = (double) object->getProperty("pan");
        if (object->hasProperty("bus"))
            spec.bus = object->getProperty("bus").toString();
        if (object->hasProperty("note"))
            spec.note = (int) object->getProperty("note");
        if (object->hasProperty("params"))
        {
            spec.params = object->getProperty("params");
            if (spec.params.getDynamicObject() == nullptr)
            {
                error = "manifest item " + juce::String(index) + ".params must be an object";
                return false;
            }
        }
        if (! parseEffects(object->getProperty("effects"),
                           spec.effects,
                           "manifest item " + juce::String(index) + ".effects",
                           error))
            return false;

        spec.gain = juce::jlimit(0.0, 2.0, spec.gain);
        spec.pan = juce::jlimit(-1.0, 1.0, spec.pan);
        spec.note = juce::jlimit(0, 127, spec.note);
        specs.push_back(std::move(spec));
        ++index;
    }

    if (! busesValue.isVoid())
    {
        auto* busArray = busesValue.getArray();
        if (busArray == nullptr)
        {
            error = "manifest.buses must be an array";
            return false;
        }

        for (int busIndex = 0; busIndex < busArray->size(); ++busIndex)
        {
            auto* object = (*busArray)[busIndex].getDynamicObject();
            if (object == nullptr)
            {
                error = "manifest.buses[" + juce::String(busIndex) + "] must be an object";
                return false;
            }

            MixBusSpec bus;
            bus.name = object->getProperty("name").toString().trim();
            if (bus.name.isEmpty() || bus.name == "master")
            {
                error = "manifest.buses[" + juce::String(busIndex) + "] has an invalid name";
                return false;
            }
            for (const auto& existing : busSpecs)
                if (existing.name == bus.name)
                {
                    error = "duplicate bus name: " + bus.name;
                    return false;
                }

            if (object->hasProperty("gain"))
                bus.gain = (double) object->getProperty("gain");
            if (object->hasProperty("pan"))
                bus.pan = (double) object->getProperty("pan");
            if (object->hasProperty("mute"))
                bus.mute = (bool) object->getProperty("mute");
            if (! parseEffects(object->getProperty("effects"),
                               bus.effects,
                               "manifest.buses[" + juce::String(busIndex) + "].effects",
                               error))
                return false;

            bus.gain = juce::jlimit(0.0, 2.0, bus.gain);
            bus.pan = juce::jlimit(-1.0, 1.0, bus.pan);
            busSpecs.push_back(std::move(bus));
        }
    }

    if (! parseEffects(masterEffectsValue, masterEffects, "master_effects", error))
        return false;

    if (specs.empty() && ! allowEmpty)
    {
        error = "manifest has no tracks";
        return false;
    }
    return true;
}

std::unique_ptr<juce::AudioBuffer<float>> loadAudioAsset(const juce::File& file, juce::String& error)
{
    if (! file.existsAsFile())
    {
        error = "audio file not found: " + file.getFullPathName();
        return nullptr;
    }
    juce::AudioFormatManager formats;
    formats.registerBasicFormats();
    std::unique_ptr<juce::AudioFormatReader> reader(formats.createReaderFor(file));
    if (reader == nullptr || reader->lengthInSamples <= 0)
    {
        error = "cannot read audio file: " + file.getFullPathName();
        return nullptr;
    }

    const auto samples = (int) juce::jmin<juce::int64>(reader->lengthInSamples, (juce::int64) INT_MAX);
    auto buffer = std::make_unique<juce::AudioBuffer<float>>(2, samples);
    buffer->clear();
    reader->read(buffer.get(), 0, samples, 0, true, reader->numChannels > 1);
    if (reader->numChannels == 1)
        buffer->copyFrom(1, 0, *buffer, 0, 0, samples);
    return buffer;
}

bool applyStateAndParams(juce::AudioPluginInstance& instance,
                         const juce::String& statePath,
                         const juce::var& params,
                         const juce::String& context,
                         juce::String& error)
{
    if (statePath.isNotEmpty())
    {
        juce::String stateError;
        if (! tsov::PluginHost::loadState(instance, juce::File(statePath), stateError))
        {
            error = context + " state load failed: " + stateError;
            return false;
        }
    }

    if (! params.isVoid())
    {
        juce::String paramsError;
        if (! tsov::PluginHost::applyParams(instance, params, paramsError))
        {
            error = context + " params failed: " + paramsError;
            return false;
        }
    }

    return true;
}

std::unique_ptr<juce::AudioPluginInstance> createEffectFromSpec(const MixEffectSpec& spec,
                                                               double sampleRate,
                                                               int blockSize,
                                                               const juce::String& context,
                                                               juce::String& error)
{
    auto instance = tsov::PluginHost::createEffect(spec.plugin, sampleRate, blockSize, error);
    if (instance == nullptr)
    {
        error = context + " load failed: " + error;
        return {};
    }

    if (! applyStateAndParams(*instance, spec.state, spec.params, context, error))
        return {};

    return instance;
}

std::unique_ptr<tsov::BuiltinEffect> createBuiltinEffectFromSpec(const MixEffectSpec& spec,
                                                                 double sampleRate,
                                                                 int blockSize,
                                                                 const juce::String& context,
                                                                 juce::String& error)
{
    if (! tsov::BuiltinEffect::isSupportedKind(spec.kind))
    {
        error = context + " unsupported builtin kind: " + spec.kind;
        return {};
    }

    auto effect = std::make_unique<tsov::BuiltinEffect>(spec.kind);
    effect->prepare(sampleRate, blockSize);
    effect->setParams(spec.params);
    return effect;
}

bool addEffectsToTrack(tsov::MixEngine& engine,
                       int trackIndex,
                       const std::vector<MixEffectSpec>& effects,
                       double sampleRate,
                       int blockSize,
                       juce::String& error)
{
    for (int i = 0; i < (int) effects.size(); ++i)
    {
        const auto& spec = effects[(size_t) i];
        const auto context = "track " + juce::String(trackIndex)
                           + " effect " + juce::String(i);

        if (spec.type == "builtin")
        {
            auto builtin = createBuiltinEffectFromSpec(spec, sampleRate, blockSize, context, error);
            if (builtin == nullptr)
                return false;
            if (! engine.addTrackBuiltinEffect(trackIndex,
                                               std::move(builtin),
                                               spec.name,
                                               spec.bypass))
            {
                error = context + " could not be added";
                return false;
            }
        }
        else
        {
            auto instance = createEffectFromSpec(spec, sampleRate, blockSize, context, error);
            if (instance == nullptr)
                return false;
            if (! engine.addTrackEffect(trackIndex,
                                        std::move(instance),
                                        spec.name,
                                        spec.plugin,
                                        spec.bypass))
            {
                error = context + " could not be added";
                return false;
            }
        }
    }
    return true;
}

bool addMasterEffectsToEngine(tsov::MixEngine& engine,
                              const std::vector<MixEffectSpec>& effects,
                              double sampleRate,
                              int blockSize,
                              juce::String& error)
{
    for (int i = 0; i < (int) effects.size(); ++i)
    {
        const auto& spec = effects[(size_t) i];
        const auto context = "master effect " + juce::String(i);

        if (spec.type == "builtin")
        {
            auto builtin = createBuiltinEffectFromSpec(spec, sampleRate, blockSize, context, error);
            if (builtin == nullptr)
                return false;
            if (! engine.addMasterBuiltinEffect(std::move(builtin),
                                                spec.name,
                                                spec.bypass))
            {
                error = context + " could not be added";
                return false;
            }
        }
        else
        {
            auto instance = createEffectFromSpec(spec, sampleRate, blockSize, context, error);
            if (instance == nullptr)
                return false;
            if (! engine.addMasterEffect(std::move(instance),
                                         spec.name,
                                         spec.plugin,
                                         spec.bypass))
            {
                error = context + " could not be added";
                return false;
            }
        }
    }
    return true;
}

bool addEffectsToBus(tsov::MixEngine& engine,
                     int busIndex,
                     const std::vector<MixEffectSpec>& effects,
                     double sampleRate,
                     int blockSize,
                     juce::String& error)
{
    for (int i = 0; i < (int) effects.size(); ++i)
    {
        const auto& spec = effects[(size_t) i];
        const auto context = "bus " + juce::String(busIndex)
                           + " effect " + juce::String(i);

        if (spec.type == "builtin")
        {
            auto builtin = createBuiltinEffectFromSpec(spec, sampleRate, blockSize, context, error);
            if (builtin == nullptr)
                return false;
            if (! engine.addBusBuiltinEffect(busIndex,
                                             std::move(builtin),
                                             spec.name,
                                             spec.bypass))
            {
                error = context + " could not be added";
                return false;
            }
        }
        else
        {
            auto instance = createEffectFromSpec(spec, sampleRate, blockSize, context, error);
            if (instance == nullptr)
                return false;
            if (! engine.addBusEffect(busIndex,
                                      std::move(instance),
                                      spec.name,
                                      spec.plugin,
                                      spec.bypass))
            {
                error = context + " could not be added";
                return false;
            }
        }
    }
    return true;
}

bool addBusSpecsToEngine(tsov::MixEngine& engine,
                         const std::vector<MixBusSpec>& buses,
                         double sampleRate,
                         int blockSize,
                         juce::String& error)
{
    for (const auto& spec : buses)
    {
        const auto busIndex = engine.addBus(spec.name,
                                            (float) spec.gain,
                                            (float) spec.pan,
                                            spec.mute);
        if (busIndex < 0)
        {
            error = "could not add bus: " + spec.name;
            return false;
        }
        if (! addEffectsToBus(engine, busIndex, spec.effects, sampleRate, blockSize, error))
            return false;
    }
    return true;
}

bool addMixSpecToEngine(tsov::MixEngine& engine,
                        const MixTrackSpec& spec,
                        double sampleRate,
                        int blockSize,
                        bool testPattern,
                        juce::String& error)
{
    int trackIndex = -1;

    if (spec.type == "audio")
    {
        auto audio = loadAudioAsset(juce::File(spec.audio), error);
        if (audio == nullptr)
            return false;
        trackIndex = engine.addAudioTrack(std::move(audio), spec.name,
                                          (float) spec.gain, (float) spec.pan);
        if (trackIndex < 0)
        {
            error = "addAudioTrack failed";
            return false;
        }
    }
    else if (spec.type == "sf2")
    {
        auto synth = std::make_unique<tsov::SF2Synth>();
        if (! synth->load(spec.soundfont, spec.bank, spec.program, sampleRate, {}, error))
            return false;
        trackIndex = engine.addSf2Track(std::move(synth), spec.name,
                                        (float) spec.gain, (float) spec.pan,
                                        spec.note - 60, testPattern);
        if (trackIndex < 0)
        {
            error = "addSf2Track failed";
            return false;
        }
    }
    else
    {
        if (spec.type != "vst3")
        {
            error = "unsupported track type: " + spec.type;
            return false;
        }

        auto instance = tsov::PluginHost::create(spec.plugin, sampleRate, blockSize, error);
        if (instance == nullptr)
            return false;
        if (! applyStateAndParams(*instance, spec.state, spec.params, "track instrument", error))
            return false;
        trackIndex = engine.addTrack(std::move(instance), spec.name,
                                     (float) spec.gain, (float) spec.pan,
                                     spec.note - 60, testPattern);
        if (trackIndex < 0)
        {
            error = "addTrack failed";
            return false;
        }
    }

    if (! addEffectsToTrack(engine, trackIndex, spec.effects, sampleRate, blockSize, error))
        return false;
    engine.setTrackRouting(trackIndex, spec.bus, {});
    return true;
}

juce::String juceVersion()
{
    return juce::String(JUCE_MAJOR_VERSION) + "."
         + juce::String(JUCE_MINOR_VERSION) + "."
         + juce::String(JUCE_BUILDNUMBER);
}

bool parseTimeSignature(const juce::String& value, int& numerator, int& denominator)
{
    const auto parts = juce::StringArray::fromTokens(value.trim(), "/", juce::String());
    if (parts.size() != 2)
        return false;

    numerator = parts[0].trim().getIntValue();
    denominator = parts[1].trim().getIntValue();
    return numerator > 0 && denominator > 0;
}

bool varIsNumeric(const juce::var& value)
{
    return value.isInt() || value.isInt64() || value.isDouble();
}

bool parseCurvePoints(const juce::var& value,
                      std::vector<tsov::MixCurvePoint>& out,
                      double sampleRate,
                      const juce::String& context,
                      juce::String& error)
{
    out.clear();
    if (value.isVoid())
        return true;

    auto* array = value.getArray();
    if (array == nullptr)
    {
        error = context + " must be an array";
        return false;
    }

    for (int i = 0; i < array->size(); ++i)
    {
        auto time = 0.0;
        auto pointValue = 0.0;
        if (auto* pair = (*array)[i].getArray())
        {
            if (pair->size() < 2 || ! varIsNumeric((*pair)[0]) || ! varIsNumeric((*pair)[1]))
            {
                error = context + "[" + juce::String(i) + "] must be [time, value]";
                return false;
            }
            time = (double) (*pair)[0];
            pointValue = (double) (*pair)[1];
        }
        else if (auto* object = (*array)[i].getDynamicObject())
        {
            const auto timeValue = object->hasProperty("time")
                                 ? object->getProperty("time")
                                 : object->getProperty("start");
            const auto valueValue = object->getProperty("value");
            if (! varIsNumeric(timeValue) || ! varIsNumeric(valueValue))
            {
                error = context + "[" + juce::String(i) + "] needs numeric time/start and value";
                return false;
            }
            time = (double) timeValue;
            pointValue = (double) valueValue;
        }
        else
        {
            error = context + "[" + juce::String(i) + "] must be a pair or object";
            return false;
        }

        if (! std::isfinite(time) || time < 0.0 || ! std::isfinite(pointValue))
        {
            error = context + "[" + juce::String(i) + "] is not finite/non-negative";
            return false;
        }
        out.push_back({ (juce::int64) std::llround(time * sampleRate), (float) pointValue });
    }

    std::stable_sort(out.begin(), out.end(), [](const tsov::MixCurvePoint& a,
                                                const tsov::MixCurvePoint& b)
    {
        return a.sample < b.sample;
    });
    return true;
}

bool parseAutomation(const juce::var& value,
                     tsov::MixAutomation& out,
                     double sampleRate,
                     const juce::String& context,
                     juce::String& error)
{
    out = {};
    if (value.isVoid())
        return true;

    auto* object = value.getDynamicObject();
    if (object == nullptr)
    {
        error = context + " must be an object";
        return false;
    }
    if (! parseCurvePoints(object->getProperty("volume"),
                           out.volume,
                           sampleRate,
                           context + ".volume",
                           error))
        return false;
    return parseCurvePoints(object->getProperty("pan"),
                            out.pan,
                            sampleRate,
                            context + ".pan",
                            error);
}

bool parseFolderAutomation(const juce::var& value,
                           std::vector<tsov::MixCurvePoint>& out,
                           double sampleRate,
                           const juce::String& context,
                           juce::String& error)
{
    if (value.isVoid())
    {
        out.clear();
        return true;
    }
    if (auto* object = value.getDynamicObject())
        return parseCurvePoints(object->getProperty("volume"), out,
                                sampleRate, context + ".volume", error);
    return parseCurvePoints(value, out, sampleRate, context, error);
}

bool parseSends(const juce::var& value,
                std::vector<tsov::MixEngine::SendSlot>& out,
                const juce::String& context,
                juce::String& error)
{
    out.clear();
    if (value.isVoid())
        return true;

    if (auto* object = value.getDynamicObject())
    {
        auto& properties = object->getProperties();
        for (int i = 0; i < properties.size(); ++i)
        {
            const auto name = properties.getName(i).toString();
            const auto amountValue = properties.getValueAt(i);
            if (! varIsNumeric(amountValue))
            {
                error = context + "." + name + " must be numeric";
                return false;
            }
            const auto amount = (double) amountValue;
            if (! std::isfinite(amount) || amount < 0.0)
            {
                error = context + "." + name + " must be finite/non-negative";
                return false;
            }
            out.push_back({ name, -1, (float) amount });
        }
        return true;
    }

    auto* array = value.getArray();
    if (array == nullptr)
    {
        error = context + " must be an object or array";
        return false;
    }
    for (int i = 0; i < array->size(); ++i)
    {
        auto* item = (*array)[i].getDynamicObject();
        if (item == nullptr)
        {
            error = context + "[" + juce::String(i) + "] must be an object";
            return false;
        }
        const auto name = item->getProperty("bus").toString().trim();
        const auto amountValue = item->getProperty("amount");
        if (name.isEmpty() || ! varIsNumeric(amountValue))
        {
            error = context + "[" + juce::String(i) + "] needs bus and numeric amount";
            return false;
        }
        const auto amount = (double) amountValue;
        if (! std::isfinite(amount) || amount < 0.0)
        {
            error = context + "[" + juce::String(i) + "].amount is invalid";
            return false;
        }
        out.push_back({ name, -1, (float) amount });
    }
    return true;
}

bool parsePerfEvents(const juce::var& value,
                     std::vector<tsov::MixPerfEvent>& out,
                     double sampleRate,
                     juce::String& error)
{
    out.clear();
    if (value.isVoid())
        return true;

    auto* array = value.getArray();
    if (array == nullptr)
    {
        error = "perf_events must be an array";
        return false;
    }

    for (int i = 0; i < array->size(); ++i)
    {
        auto* object = (*array)[i].getDynamicObject();
        if (object == nullptr)
        {
            error = "perf_events[" + juce::String(i) + "] must be an object";
            return false;
        }
        const auto timeValue = object->getProperty("time");
        const auto valueValue = object->getProperty("value");
        const auto kind = object->getProperty("kind").toString().toLowerCase();
        if (! varIsNumeric(timeValue) || ! varIsNumeric(valueValue))
        {
            error = "perf_events[" + juce::String(i) + "] needs numeric time/value";
            return false;
        }

        const auto time = (double) timeValue;
        const auto rawValue = (double) valueValue;
        if (! std::isfinite(time) || time < 0.0 || ! std::isfinite(rawValue))
        {
            error = "perf_events[" + juce::String(i) + "] has invalid time/value";
            return false;
        }

        juce::MidiMessage message;
        if (kind == "cc1" || kind == "cc11" || kind == "cc64")
        {
            const auto cc = kind == "cc1" ? 1 : (kind == "cc11" ? 11 : 64);
            message = juce::MidiMessage::controllerEvent(
                1, cc, juce::jlimit(0, 127, (int) std::llround(rawValue)));
        }
        else if (kind == "bend")
        {
            message = juce::MidiMessage::pitchWheel(
                1, juce::jlimit(0, 16383, (int) std::llround(rawValue)));
        }
        else
        {
            error = "perf_events[" + juce::String(i) + "] unsupported kind: " + kind;
            return false;
        }

        out.push_back({ (juce::int64) std::llround(time * sampleRate), message });
    }
    return true;
}

bool runBuiltinEffectSelfTest(juce::String& error)
{
    constexpr double sampleRate = 48000.0;
    constexpr int blockSize = 512;
    const std::array<juce::String, 11> kinds {
        "reverb", "delay", "compressor", "chorus", "distortion", "gain",
        "highpass", "lowpass", "limiter", "brickwall", "phaser"
    };

    for (const auto& kind : kinds)
    {
        if (! tsov::BuiltinEffect::isSupportedKind(kind))
        {
            error = "unsupported builtin kind: " + kind;
            return false;
        }

        tsov::BuiltinEffect effect(kind);
        effect.prepare(sampleRate, blockSize);

        auto* parameters = new juce::DynamicObject();
        if (kind == "reverb")
        {
            parameters->setProperty("room_size", 0.6);
            parameters->setProperty("damping", 0.4);
            parameters->setProperty("wet_level", 0.25);
            parameters->setProperty("dry_level", 0.7);
        }
        else if (kind == "delay")
        {
            parameters->setProperty("delay_seconds", 0.05);
            parameters->setProperty("feedback", 0.2);
            parameters->setProperty("mix", 0.5);
        }
        else if (kind == "compressor")
        {
            parameters->setProperty("threshold_db", -20.0);
            parameters->setProperty("ratio", 2.0);
            parameters->setProperty("attack_ms", 5.0);
            parameters->setProperty("release_ms", 100.0);
        }
        else if (kind == "chorus")
        {
            parameters->setProperty("rate_hz", 1.0);
            parameters->setProperty("depth", 0.25);
            parameters->setProperty("centre_delay_ms", 7.0);
            parameters->setProperty("feedback", 0.1);
            parameters->setProperty("mix", 0.5);
        }
        else if (kind == "distortion")
        {
            parameters->setProperty("drive_db", 25.0);
        }
        else if (kind == "gain")
        {
            parameters->setProperty("gain_db", -3.0);
        }
        else if (kind == "highpass")
        {
            parameters->setProperty("cutoff_frequency_hz", 100.0);
        }
        else if (kind == "lowpass")
        {
            parameters->setProperty("cutoff_frequency_hz", 8000.0);
        }
        else if (kind == "limiter")
        {
            parameters->setProperty("threshold_db", -10.0);
            parameters->setProperty("release_ms", 100.0);
        }
        else if (kind == "brickwall")
        {
            parameters->setProperty("ceiling_db", -1.0);
            parameters->setProperty("release_ms", 100.0);
        }
        else if (kind == "phaser")
        {
            parameters->setProperty("rate_hz", 1.0);
            parameters->setProperty("depth", 0.5);
            parameters->setProperty("centre_frequency_hz", 1300.0);
            parameters->setProperty("feedback", 0.1);
            parameters->setProperty("mix", 0.5);
        }
        effect.setParams(juce::var(parameters));

        juce::AudioBuffer<float> buffer(2, blockSize);
        for (int channel = 0; channel < buffer.getNumChannels(); ++channel)
        {
            auto* samples = buffer.getWritePointer(channel);
            for (int i = 0; i < blockSize; ++i)
            {
                const auto phase = juce::MathConstants<double>::twoPi * 440.0
                                 * (double) i / sampleRate;
                samples[i] = (float) (0.2 * std::sin(phase));
            }
        }

        effect.process(buffer);
        if (! std::isfinite(buffer.getMagnitude(0, blockSize))
            || ! std::isfinite(buffer.getMagnitude(1, blockSize))
            || buffer.getMagnitude(0, blockSize) <= 1.0e-5f
            || buffer.getMagnitude(1, blockSize) <= 1.0e-5f)
        {
            error = "builtin effect produced silent or non-finite output: " + kind;
            return false;
        }
    }

    return true;
}

int runSelfTest(bool nullDevice)
{
    juce::ScopedJuceInitialiser_GUI juceInit;

    line("tsov-host selftest");
    line("juce=" + juceVersion());
    line("application=tsov-host 0.1.0");
    line(juce::String("null_device=") + (nullDevice ? "1" : "0"));

    juce::AudioDeviceManager deviceManager;
    auto& types = deviceManager.getAvailableDeviceTypes();
    line("audio_device_types=" + juce::String(types.size()));
    for (int i = 0; i < types.size(); ++i)
        line("  device_type[" + juce::String(i) + "]=" + types[i]->getTypeName());

    juce::AudioPluginFormatManager formats;
    formats.addDefaultFormats();
    line("plugin_formats=" + juce::String(formats.getNumFormats()));
    for (int i = 0; i < formats.getNumFormats(); ++i)
        line("  plugin_format[" + juce::String(i) + "]=" + formats.getFormat(i)->getName());

    tsov::MixEngine transportSelfTest;
    juce::String transportError;
    if (! transportSelfTest.runTransportNoteReleaseSelfTest(transportError))
    {
        line("transport_note_release=failed: " + transportError);
        return 1;
    }
    line("transport_note_release=ok");

    juce::String builtinError;
    if (! runBuiltinEffectSelfTest(builtinError))
    {
        line("builtin_effects=failed: " + builtinError);
        return 1;
    }
    line("builtin_effects=ok");

    juce::String meterError;
    if (! tsov::MixEngine::runMetronomeAndMeterSelfTest(meterError))
    {
        line("metronome_and_meter=failed: " + meterError);
        return 1;
    }
    line("metronome_and_meter=ok");

    juce::Array<juce::var> perfJson;
    auto* cc11 = new juce::DynamicObject();
    cc11->setProperty("time", 0.25);
    cc11->setProperty("kind", "cc11");
    cc11->setProperty("value", 96);
    perfJson.add(juce::var(cc11));
    auto* bend = new juce::DynamicObject();
    bend->setProperty("time", 0.5);
    bend->setProperty("kind", "bend");
    bend->setProperty("value", 12000);
    perfJson.add(juce::var(bend));
    std::vector<tsov::MixPerfEvent> parsedPerf;
    juce::String perfError;
    if (! parsePerfEvents(juce::var(perfJson), parsedPerf, 48000.0, perfError)
        || parsedPerf.size() != 2
        || parsedPerf[0].sample != 12000
        || ! parsedPerf[0].message.isControllerOfType(11)
        || parsedPerf[0].message.getControllerValue() != 96
        || parsedPerf[1].sample != 24000
        || ! parsedPerf[1].message.isPitchWheel()
        || parsedPerf[1].message.getPitchWheelValue() != 12000)
    {
        line("perf_events_parse=failed: " + perfError);
        return 1;
    }
    line("perf_events_parse=ok");

    juce::String mixGraphError;
    if (! tsov::MixEngine::runMixGraphSelfTest(mixGraphError))
    {
        line("buses_sends_auto_perf=failed: " + mixGraphError);
        return 1;
    }
    line("buses_sends_auto_perf=ok");

    line("selftest=ok");
    return 0;
}

void printUsage()
{
    line("tsov-host 0.1.0 (JUCE " + juceVersion() + ")");
    line("usage:");
    line("  tsov-host --selftest [--device null]");
    line("  tsov-host --list-devices");
    line("  tsov-host --run [--device <name|null>] [--duration <sec>] [--tone <Hz>] [--gain <0..1>]");
    line("                   [--sample-rate <Hz>] [--block-size <frames>]");
    line("  tsov-host --scan-vst3");
    line("  tsov-host --plugin-test <path.vst3> [--sample-rate <Hz>] [--block-size <frames>]");
    line("  tsov-host --plugin-live <path.vst3> [--device <name|null>] [--duration <sec>] [--note <midi>] [--state <file>]");
    line("  tsov-host --plugin-editor <path.vst3> [--device <name>] [--duration <sec>] [--note <midi>] [--state <file>]");
    line("  tsov-host --mix-test <path.vst3> [--tracks <n>] [--mix-gain <g>] [--device <name|null>] [--monitor] [--record <out.wav>]");
    line("  tsov-host --mix-manifest <tracks.json> [--device <name|null>] [--duration <sec>]");
    line("  tsov-host --mix-manifest <tracks.json> --serve [--port 8765]   # IPC server");
    line("  tsov-host --mix-manifest <tracks.json> --crash-after <sec>   # watchdog test only");
    line("  tsov-host --version");
    line("  tsov-host --help");
}

int listDevices()
{
    juce::ScopedJuceInitialiser_GUI juceInit;
    juce::AudioDeviceManager deviceManager;
    auto& types = deviceManager.getAvailableDeviceTypes();

    for (int i = 0; i < types.size(); ++i)
    {
        types[i]->scanForDevices();
        line("[" + types[i]->getTypeName() + "]");
        const auto outputs = types[i]->getDeviceNames(false);
        for (const auto& name : outputs)
            line("  out: " + name);
        const auto inputs = types[i]->getDeviceNames(true);
        for (const auto& name : inputs)
            line("  in:  " + name);
    }
    return 0;
}

int runEngine(bool nullDevice,
              const juce::String& deviceSubstring,
              const juce::String& deviceTypeSubstring,
              const juce::String& pluginPath,
              double durationSeconds,
              double toneHz,
              double gain,
              double sampleRate,
              int blockSize,
              int testNote,
              const juce::String& statePath)
{
    juce::ScopedJuceInitialiser_GUI juceInit;

    tsov::AudioEngine engine;
    tsov::AudioEngine::Config config;
    config.deviceSubstring = deviceSubstring;
    config.deviceTypeSubstring = deviceTypeSubstring;
    config.sampleRate = sampleRate;
    config.blockSize = blockSize;
    config.toneHz = toneHz;
    config.gain = gain;
    config.testNote = testNote;

    if (pluginPath.isNotEmpty())
    {
        juce::String pluginError;
        auto instance = tsov::PluginHost::create(pluginPath, sampleRate, blockSize, pluginError);
        if (instance == nullptr)
        {
            std::cerr << "plugin load failed: " << pluginError << std::endl;
            return 4;
        }
        if (statePath.isNotEmpty())
        {
            juce::String stateError;
            if (! tsov::PluginHost::loadState(*instance, juce::File(statePath), stateError))
                std::cerr << "state load failed: " << stateError << std::endl;
        }
        engine.setPlugin(std::move(instance));
    }

    if (nullDevice)
    {
        const auto blocks = (int) std::lround(durationSeconds * sampleRate / blockSize);
        const auto start = juce::Time::getMillisecondCounterHiRes();
        engine.runNull(blocks);
        const auto elapsed = juce::Time::getMillisecondCounterHiRes() - start;
        line("mode=null");
        line("sample_rate=" + juce::String(sampleRate));
        line("block_size=" + juce::String(blockSize));
        line("blocks=" + juce::String(blocks));
        line("frames=" + juce::String((juce::int64) engine.framesRendered()));
        line("callbacks=" + juce::String(engine.callbackCount()));
        line("elapsed_ms=" + juce::String(elapsed, 1));
        line("tone_hz=" + juce::String(toneHz));
        line("plugin=" + engine.pluginName());
        line("plugin_peak=" + juce::String(engine.pluginPeak(), 6));
        line("run=ok");
        return 0;
    }

    juce::String error;
    if (! engine.open(config, error))
    {
        std::cerr << "open failed: " << error << std::endl;
        return 3;
    }

    if (error.isNotEmpty())
        std::cerr << "warning: " << error << std::endl;

    const auto sampleRateActual = engine.sampleRate();
    const auto blockSizeActual = engine.blockSize();
    const auto sleepMs = (int) std::lround(durationSeconds * 1000.0);
    juce::Thread::sleep(sleepMs);

    const auto frames = engine.framesRendered();
    const auto callbacks = engine.callbackCount();
    const auto xruns = engine.xrunCount();
    const auto latency = engine.outputLatencySamples();
    juce::String rates;
    for (auto rate : engine.availableSampleRates())
        rates << (rates.isEmpty() ? "" : ",") << rate;
    juce::String buffers;
    for (auto size : engine.availableBufferSizes())
        buffers << (buffers.isEmpty() ? "" : ",") << size;
    const auto name = engine.deviceName();
    const auto typeName = engine.deviceTypeName();
    engine.close();

    line("mode=live");
    line("device=" + name);
    line("device_type=" + typeName);
    line("sample_rate=" + juce::String(sampleRateActual));
    line("block_size=" + juce::String(blockSizeActual));
    line("available_sample_rates=" + rates);
    line("available_buffer_sizes=" + buffers);
    line("frames=" + juce::String((juce::int64) frames));
    line("callbacks=" + juce::String(callbacks));
    line("xruns=" + juce::String(xruns));
    line("output_latency_samples=" + juce::String(latency));
    line("tone_hz=" + juce::String(toneHz));
    line("plugin=" + engine.pluginName());
    line("plugin_peak=" + juce::String(engine.pluginPeak(), 6));
    line("run=ok");
    return 0;
}

int scanVst3()
{
    juce::ScopedJuceInitialiser_GUI juceInit;
    juce::String error;
    const auto entries = tsov::PluginHost::scan(tsov::PluginHost::defaultSearchPaths(), error);
    if (error.isNotEmpty())
    {
        std::cerr << "scan failed: " << error << std::endl;
        return 3;
    }

    line("vst3_count=" + juce::String((int) entries.size()));
    for (const auto& entry : entries)
    {
        line("plugin=" + entry.name);
        line("  manufacturer=" + entry.manufacturer);
        line("  path=" + entry.path);
        line("  format=" + entry.format);
        line("  id=" + entry.identifier);
    }
    line("scan=ok");
    return 0;
}

int testPlugin(const juce::String& path, double sampleRate, int blockSize)
{
    juce::ScopedJuceInitialiser_GUI juceInit;
    juce::String error;
    const auto report = tsov::PluginHost::test(path, sampleRate, blockSize, error);
    if (error.isNotEmpty())
    {
        std::cerr << "plugin test failed: " << error << std::endl;
        return 3;
    }
    if (report.isEmpty())
    {
        std::cerr << "plugin test failed: empty report" << std::endl;
        return 3;
    }

    line(report);
    return 0;
}

int runPluginEditor(const juce::String& pluginPath,
                    const juce::String& deviceSubstring,
                    const juce::String& deviceTypeSubstring,
                    double durationSeconds,
                    double sampleRate,
                    int blockSize,
                    int testNote,
                    const juce::String& statePath)
{
    juce::ScopedJuceInitialiser_GUI juceInit;

    juce::String pluginError;
    auto instance = tsov::PluginHost::create(pluginPath, sampleRate, blockSize, pluginError);
    if (instance == nullptr)
    {
        std::cerr << "plugin load failed: " << pluginError << std::endl;
        return 4;
    }

    if (statePath.isNotEmpty())
    {
        juce::String stateError;
        if (! tsov::PluginHost::loadState(*instance, juce::File(statePath), stateError))
            std::cerr << "state load failed: " << stateError << std::endl;
    }

    auto* editor = instance->createEditorIfNeeded();
    if (editor == nullptr)
    {
        std::cerr << "plugin has no editor: " << instance->getName() << std::endl;
        return 5;
    }

    tsov::AudioEngine engine;
    tsov::AudioEngine::Config config;
    config.deviceSubstring = deviceSubstring;
    config.deviceTypeSubstring = deviceTypeSubstring;
    config.sampleRate = sampleRate;
    config.blockSize = blockSize;
    config.toneHz = 0.0;
    config.testNote = testNote;
    engine.setPlugin(std::move(instance));

    juce::String error;
    if (! engine.open(config, error))
    {
        std::cerr << "open failed: " << error << std::endl;
        return 3;
    }

    juce::DocumentWindow window("tsov-host · " + engine.pluginName(),
                                juce::Colours::darkgrey,
                                juce::DocumentWindow::allButtons);
    window.setUsingNativeTitleBar(true);
    window.setContentOwned(editor, true);
    window.setResizable(true, false);
    window.centreWithSize(juce::jmax(480, editor->getWidth()), juce::jmax(320, editor->getHeight()));
    window.setVisible(true);
    window.toFront(true);

    int64_t frames = 0;
    int callbacks = 0;
    int xruns = 0;
    int latency = 0;
    float peak = 0.0f;
    juce::String pluginName;
    juce::String deviceName;
    double actualRate = 0.0;
    int actualBlock = 0;
    bool stateSaved = false;

    // Tear the editor/plugin down while the message loop is still running:
    // Kontakt 8's destructor needs the message thread; doing it after
    // stopDispatchLoop() hangs the process (P78).
    juce::Timer::callAfterDelay((int) std::lround(durationSeconds * 1000.0), [&]
    {
        window.setVisible(false);
        window.clearContentComponent();

        frames = engine.framesRendered();
        callbacks = engine.callbackCount();
        xruns = engine.xrunCount();
        latency = engine.outputLatencySamples();
        peak = engine.pluginPeak();
        pluginName = engine.pluginName();
        deviceName = engine.deviceName();
        actualRate = engine.sampleRate();
        actualBlock = engine.blockSize();

        if (statePath.isNotEmpty())
        {
            auto* plugin = engine.pluginInstance();
            if (plugin != nullptr)
            {
                juce::String stateError;
                stateSaved = tsov::PluginHost::saveState(*plugin, juce::File(statePath), stateError);
                if (! stateSaved)
                    std::cerr << "state save failed: " << stateError << std::endl;
            }
        }

        engine.close();
        engine.setPlugin(nullptr);
        juce::MessageManager::getInstance()->stopDispatchLoop();
    });

    juce::MessageManager::getInstance()->runDispatchLoop();

    if (window.getContentComponent() != nullptr)
    {
        window.setVisible(false);
        window.clearContentComponent();
    }

    line("mode=plugin-editor");
    line("plugin=" + pluginName);
    line("device=" + deviceName);
    line("sample_rate=" + juce::String(actualRate));
    line("block_size=" + juce::String(actualBlock));
    line("frames=" + juce::String((juce::int64) frames));
    line("callbacks=" + juce::String(callbacks));
    line("xruns=" + juce::String(xruns));
    line("output_latency_samples=" + juce::String(latency));
    line("plugin_peak=" + juce::String(peak, 6));
    if (statePath.isNotEmpty())
    {
        line("state_path=" + statePath);
        line("state_saved=" + juce::String(stateSaved ? 1 : 0));
    }
    line("editor=ok");
    std::cout.flush();
    // Kontakt 8 blocks in ExitProcess/DLL detach after the editor closes.
    // The device and plugin are already released above; terminate the process
    // without running DLL detach so --plugin-editor can be scripted (P78).
#if defined(_WIN32)
    ::TerminateProcess(::GetCurrentProcess(), 0);
#else
    std::_Exit(0);
#endif
    return 0;
}

int runMixEngine(bool nullDevice,
                 const juce::String& deviceSubstring,
                 const juce::String& deviceTypeSubstring,
                 const juce::String& pluginPath,
                 const juce::String& manifestPath,
                 double durationSeconds,
                 double sampleRate,
                 int blockSize,
                 int requestedTracks,
                 bool monitorInput,
                 const juce::String& recordPath,
                 double trackGain,
                 double crashAfterSeconds)
{
    if (crashAfterSeconds > 0.0)
    {
        std::thread([crashAfterSeconds]
        {
            std::this_thread::sleep_for(std::chrono::milliseconds((long long) std::lround(crashAfterSeconds * 1000.0)));
#if defined(_WIN32)
            ::TerminateProcess(::GetCurrentProcess(), 0xC0000005);
#else
            std::abort();
#endif
        }).detach();
    }

    juce::ScopedJuceInitialiser_GUI juceInit;

    tsov::MixEngine engine;
    tsov::MixEngine::Config config;
    config.deviceSubstring = deviceSubstring;
    config.deviceTypeSubstring = deviceTypeSubstring;
    config.sampleRate = sampleRate;
    config.blockSize = blockSize;
    config.inputChannels = (monitorInput || recordPath.isNotEmpty()) ? 2 : 0;
    config.monitorInput = monitorInput;

    const auto trackCount = juce::jlimit(1, 16, requestedTracks);

    std::vector<MixTrackSpec> specs;
    std::vector<MixBusSpec> busSpecs;
    std::vector<MixEffectSpec> masterEffectSpecs;
    if (manifestPath.isNotEmpty())
    {
        juce::String manifestError;
        if (! loadMixManifest(juce::File(manifestPath), specs, busSpecs,
                              masterEffectSpecs, manifestError))
        {
            std::cerr << "manifest load failed: " << manifestError << std::endl;
            return 6;
        }
        if (specs.size() > 16)
        {
            std::cerr << "manifest has too many tracks (max 16)" << std::endl;
            return 6;
        }
    }
    else
    {
        for (int i = 0; i < trackCount; ++i)
        {
            MixTrackSpec spec;
            spec.name = "track-" + juce::String(i + 1);
            spec.plugin = pluginPath;
            spec.gain = juce::jlimit(0.0, 2.0, trackGain);
            spec.pan = i == 0 ? -0.35 : (i == 1 ? 0.35 : 0.0);
            spec.note = 60 + i * 4;
            specs.push_back(std::move(spec));
        }
    }

    {
        juce::String busLoadError;
        if (! addBusSpecsToEngine(engine, busSpecs, sampleRate, blockSize, busLoadError))
        {
            std::cerr << "bus load failed: " << busLoadError << std::endl;
            return 4;
        }
    }

    for (size_t i = 0; i < specs.size(); ++i)
    {
        juce::String loadError;
        if (! addMixSpecToEngine(engine, specs[i], sampleRate, blockSize, true, loadError))
        {
            std::cerr << "track " << i << " load failed: " << loadError << std::endl;
            return 4;
        }
    }
    if (! masterEffectSpecs.empty())
    {
        juce::String masterLoadError;
        if (! addMasterEffectsToEngine(engine, masterEffectSpecs, sampleRate, blockSize, masterLoadError))
        {
            std::cerr << "master effect load failed: " << masterLoadError << std::endl;
            return 4;
        }
    }
    const auto actualTrackCount = (int) specs.size();
    engine.play();

    if (nullDevice)
    {
        const auto blocks = (int) std::lround(durationSeconds * sampleRate / blockSize);
        engine.runNull(blocks);
        line("mode=mix-null");
        line("tracks=" + juce::String(engine.trackCount()));
        line("frames=" + juce::String((juce::int64) engine.framesRendered()));
        line("callbacks=" + juce::String(engine.callbackCount()));
        line("master_peak=" + juce::String(engine.masterPeak(), 6));
        for (int i = 0; i < engine.trackCount(); ++i)
        {
            const auto info = engine.trackInfo(i);
            line("track[" + juce::String(i) + "].name=" + info.name);
            line("track[" + juce::String(i) + "].notes=" + juce::String(info.noteCount));
            line("track[" + juce::String(i) + "].peak=" + juce::String(engine.trackPeak(i), 6));
        }
        line("mix=ok");
        return 0;
    }

    juce::String error;
    if (! engine.open(config, error))
    {
        std::cerr << "open failed: " << error << std::endl;
        return 3;
    }
    if (error.isNotEmpty())
        std::cerr << "warning: " << error << std::endl;

    juce::String recordError;
    if (recordPath.isNotEmpty())
    {
        if (! engine.startRecording(juce::File(recordPath), 2, recordError))
            std::cerr << "record start failed: " << recordError << std::endl;
    }

    const auto actualRate = engine.sampleRate();
    const auto actualBlock = engine.blockSize();
    const auto name = engine.deviceName();
    const auto typeName = engine.deviceTypeName();
    const auto latency = engine.outputLatencySamples();
    juce::Thread::sleep((int) std::lround(durationSeconds * 1000.0));

    const auto frames = engine.framesRendered();
    const auto callbacks = engine.callbackCount();
    const auto xruns = engine.xrunCount();
    const auto masterPeak = engine.masterPeak();
    const auto inputPeak = engine.inputPeak();
    const auto playhead = engine.playheadSamples();
    const auto recordedFrames = engine.recordedFrames();
    const auto recordDropouts = engine.recordingDropouts();
    engine.stopRecording();
    engine.close();
    const auto recordBytes = recordPath.isNotEmpty() ? juce::File(recordPath).getSize() : (juce::int64) 0;

    line("mode=mix");
    line("device=" + name);
    line("device_type=" + typeName);
    line("sample_rate=" + juce::String(actualRate));
    line("block_size=" + juce::String(actualBlock));
    line("tracks=" + juce::String(actualTrackCount));
    line("frames=" + juce::String((juce::int64) frames));
    line("callbacks=" + juce::String(callbacks));
    line("xruns=" + juce::String(xruns));
    line("output_latency_samples=" + juce::String(latency));
    line("playhead_samples=" + juce::String((juce::int64) playhead));
    line("input_peak=" + juce::String(inputPeak, 6));
    line("master_peak=" + juce::String(masterPeak, 6));
    if (recordPath.isNotEmpty())
    {
        line("record_path=" + recordPath);
        line("record_frames=" + juce::String((juce::int64) recordedFrames));
        line("record_dropouts=" + juce::String(recordDropouts));
        line("record_bytes=" + juce::String((juce::int64) recordBytes));
    }
    for (int i = 0; i < actualTrackCount; ++i)
    {
        line("track[" + juce::String(i) + "].name=" + engine.trackInfo(i).name);
        line("track[" + juce::String(i) + "].peak=" + juce::String(engine.trackPeak(i), 6));
    }
    line("mix=ok");
    return 0;
}

struct EditorKey
{
    juce::String target;
    int track = -1;
    int fxIndex = -1;

    bool operator== (const EditorKey& other) const
    {
        return target == other.target && track == other.track && fxIndex == other.fxIndex;
    }
};

class PluginEditorWindow final : public juce::DocumentWindow
{
public:
    PluginEditorWindow(const juce::String& title, juce::Colour background)
        : DocumentWindow(title, background, DocumentWindow::allButtons)
    {
    }

    void closeButtonPressed() override
    {
        if (onClose)
            onClose();
    }

    std::function<void()> onClose;
};

class EditorManager
{
public:
    struct OpenResult
    {
        bool ok = false;
        bool alreadyOpen = false;
        juce::String error;
        juce::String plugin;
        juce::String statePath;
        int windowCount = 0;
    };

    explicit EditorManager(tsov::MixEngine& engineToUse)
        : engine(engineToUse)
    {
    }

    OpenResult open(const juce::String& target,
                    int trackIndex,
                    int fxIndex,
                    const juce::String& statePath)
    {
        OpenResult result;
        const auto normalisedTarget = target.toLowerCase();
        if (normalisedTarget != "track"
            && normalisedTarget != "effect"
            && normalisedTarget != "bus_effect"
            && normalisedTarget != "master_effect")
        {
            result.error = "target must be track, effect, bus_effect, or master_effect";
            return result;
        }

        juce::String pluginName;
        juce::String pluginPath;
        auto* plugin = engine.findPlugin(normalisedTarget, trackIndex, fxIndex, &pluginName, &pluginPath);
        if (plugin == nullptr)
        {
            result.error = "plugin not found";
            return result;
        }

        const EditorKey key { normalisedTarget, trackIndex, fxIndex };
        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            for (auto& entry : windows)
            {
                if (! (entry.key == key))
                    continue;

                if (statePath.isNotEmpty())
                    entry.statePath = statePath;
                result.ok = true;
                result.alreadyOpen = true;
                result.plugin = entry.pluginName;
                result.statePath = entry.statePath;
                result.windowCount = (int) windows.size();
                if (entry.window != nullptr)
                    entry.window->toFront(true);
                return result;
            }
        }

        auto* editor = plugin->createEditorIfNeeded();
        if (editor == nullptr)
        {
            result.error = "plugin did not provide an editor";
            return result;
        }

        auto window = std::make_unique<PluginEditorWindow>(
            "tsov-host - " + (pluginName.isEmpty() ? plugin->getName() : pluginName),
            juce::Colours::darkgrey);
        window->setUsingNativeTitleBar(true);
        window->setContentOwned(editor, true);
        window->setResizable(true, false);
        window->centreWithSize(juce::jmax(480, editor->getWidth()),
                               juce::jmax(320, editor->getHeight()));
        window->onClose = [this, key]
        {
            juce::MessageManager::callAsync([this, key]
            {
                closeByKey(key);
            });
        };

        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            Entry entry;
            entry.key = key;
            entry.pluginName = pluginName.isEmpty() ? plugin->getName() : pluginName;
            entry.pluginPath = pluginPath;
            entry.statePath = statePath;
            entry.window = std::move(window);
            windows.push_back(std::move(entry));
            result.windowCount = (int) windows.size();
        }

        auto& addedWindow = windows.back().window;
        addedWindow->setVisible(true);
        addedWindow->toFront(true);

        result.ok = true;
        result.plugin = pluginName.isEmpty() ? plugin->getName() : pluginName;
        result.statePath = statePath;
        return result;
    }

    int close(const juce::String& target, int trackIndex, int fxIndex, bool all)
    {
        std::vector<EditorKey> keys;
        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            for (const auto& entry : windows)
            {
                const auto matches = all
                    || (target == "track"
                        && entry.key.target == "track"
                        && (trackIndex < 0 || entry.key.track == trackIndex))
                    || (target == "effect"
                        && entry.key.target == "effect"
                        && (trackIndex < 0 || entry.key.track == trackIndex)
                        && (fxIndex < 0 || entry.key.fxIndex == fxIndex))
                    || (target == "bus_effect"
                        && entry.key.target == "bus_effect"
                        && (trackIndex < 0 || entry.key.track == trackIndex)
                        && (fxIndex < 0 || entry.key.fxIndex == fxIndex))
                    || (target == "master_effect"
                        && entry.key.target == "master_effect"
                        && (fxIndex < 0 || entry.key.fxIndex == fxIndex));
                if (matches)
                    keys.push_back(entry.key);
            }
        }

        int closed = 0;
        for (const auto& key : keys)
            if (closeByKey(key))
                ++closed;
        return closed;
    }

    int closeAll()
    {
        return close({}, -1, -1, true);
    }

    juce::var statusObject() const
    {
        const juce::CriticalSection::ScopedLockType lock(windowsLock);

        auto* result = new juce::DynamicObject();
        result->setProperty("open", ! windows.empty());
        result->setProperty("count", (int) windows.size());
        result->setProperty("closed_epoch", (juce::int64) closedEpoch);
        result->setProperty("last_closed_epoch", (juce::int64) closedEpoch);
        result->setProperty("last_saved_plugin", lastSavedPlugin);
        result->setProperty("last_saved_state_path", lastSavedStatePath);
        result->setProperty("last_saved_ok", lastSavedOk);

        juce::Array<juce::var> windowArray;
        for (const auto& entry : windows)
        {
            auto* window = new juce::DynamicObject();
            window->setProperty("target", entry.key.target);
            window->setProperty("track", entry.key.track);
            window->setProperty("fx_index", entry.key.fxIndex);
            window->setProperty("plugin", entry.pluginName);
            window->setProperty("state_path", entry.statePath);
            windowArray.add(juce::var(window));
        }
        result->setProperty("windows", windowArray);

        if (! windows.empty())
        {
            result->setProperty("plugin", windows.front().pluginName);
            result->setProperty("state_path", windows.front().statePath);
        }
        else
        {
            result->setProperty("plugin", juce::String());
            result->setProperty("state_path", juce::String());
        }

        return juce::var(result);
    }

private:
    struct Entry
    {
        EditorKey key;
        juce::String pluginName;
        juce::String pluginPath;
        juce::String statePath;
        std::unique_ptr<PluginEditorWindow> window;
    };

    bool closeByKey(const EditorKey& key)
    {
        jassert(juce::MessageManager::getInstance()->isThisTheMessageThread());

        Entry entry;
        bool found = false;
        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            auto it = std::find_if(windows.begin(), windows.end(), [&key](const Entry& candidate)
            {
                return candidate.key == key;
            });
            if (it != windows.end())
            {
                entry = std::move(*it);
                windows.erase(it);
                ++closedEpoch;
                found = true;
            }
        }

        if (! found)
            return false;

        bool savedOk = true;
        if (entry.statePath.isNotEmpty())
        {
            auto* plugin = engine.findPlugin(entry.key.target, entry.key.track, entry.key.fxIndex);
            if (plugin == nullptr)
            {
                savedOk = false;
            }
            else
            {
                juce::String saveError;
                savedOk = tsov::PluginHost::saveState(*plugin, juce::File(entry.statePath), saveError);
                if (! savedOk)
                    std::cerr << "editor state save failed: " << saveError << std::endl;
            }
        }

        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            lastSavedPlugin = entry.pluginName;
            lastSavedStatePath = entry.statePath;
            lastSavedOk = savedOk;
        }

        if (entry.window != nullptr)
        {
            entry.window->setVisible(false);
            entry.window->clearContentComponent();
        }
        return true;
    }

    tsov::MixEngine& engine;
    mutable juce::CriticalSection windowsLock;
    std::vector<Entry> windows;
    juce::int64 closedEpoch = 0;
    juce::String lastSavedPlugin;
    juce::String lastSavedStatePath;
    bool lastSavedOk = false;
};

struct MessageThreadCall
{
    std::function<void()> function;
    juce::WaitableEvent done;
    juce::String error;
};

bool runOnMessageThread(std::function<void()> function, juce::String& error)
{
    auto* messageManager = juce::MessageManager::getInstance();
    if (messageManager->isThisTheMessageThread())
    {
        try
        {
            function();
            return true;
        }
        catch (const std::exception& exception)
        {
            error = exception.what();
        }
        catch (...)
        {
            error = "unknown exception on message thread";
        }
        return false;
    }

    auto call = std::make_shared<MessageThreadCall>();
    call->function = std::move(function);
    if (! juce::MessageManager::callAsync([call]
        {
            try
            {
                call->function();
            }
            catch (const std::exception& exception)
            {
                call->error = exception.what();
            }
            catch (...)
            {
                call->error = "unknown exception on message thread";
            }

            call->done.signal();
        }))
    {
        error = "could not post work to the message thread";
        return false;
    }

    call->done.wait();
    if (call->error.isNotEmpty())
    {
        error = call->error;
        return false;
    }
    return true;
}

int runIpcServer(const juce::String& manifestPath,
                 int port,
                 bool nullDevice,
                 const juce::String& deviceSubstring,
                 const juce::String& deviceTypeSubstring,
                 double sampleRate,
                 int blockSize,
                 double trackGain,
                 int inputChannels,
                 bool monitorInput)
{
    juce::ScopedJuceInitialiser_GUI juceInit;

    tsov::MixEngine engine;
    tsov::MixEngine::Config config;
    config.deviceSubstring = deviceSubstring;
    config.deviceTypeSubstring = deviceTypeSubstring;
    config.sampleRate = sampleRate;
    config.blockSize = blockSize;
    config.inputChannels = juce::jlimit(0, 2, inputChannels);
    config.monitorInput = monitorInput;

    std::vector<MixTrackSpec> specs;
    std::vector<MixBusSpec> busSpecs;
    std::vector<MixEffectSpec> masterEffectSpecs;
    juce::String manifestError;
    if (! loadMixManifest(juce::File(manifestPath), specs, busSpecs,
                          masterEffectSpecs, manifestError, true))
    {
        std::cerr << "manifest load failed: " << manifestError << std::endl;
        return 6;
    }
    if (specs.size() > 16)
    {
        std::cerr << "manifest track count invalid" << std::endl;
        return 6;
    }

    {
        juce::String busLoadError;
        if (! addBusSpecsToEngine(engine, busSpecs, sampleRate, blockSize, busLoadError))
        {
            std::cerr << "bus load failed: " << busLoadError << std::endl;
            return 4;
        }
    }

    for (const auto& spec : specs)
    {
        juce::String loadError;
        if (! addMixSpecToEngine(engine, spec, sampleRate, blockSize, false, loadError))
        {
            std::cerr << "track load failed: " << loadError << std::endl;
            return 4;
        }
    }
    {
        juce::String masterLoadError;
        if (! addMasterEffectsToEngine(engine, masterEffectSpecs, sampleRate, blockSize, masterLoadError))
        {
            std::cerr << "master effect load failed: " << masterLoadError << std::endl;
            return 4;
        }
    }

    if (nullDevice)
    {
        engine.runNull(0);
        engine.stop();
    }
    else
    {
        juce::String openError;
        if (! engine.open(config, openError))
        {
            std::cerr << "open failed: " << openError << std::endl;
            return 3;
        }
        engine.stop();
    }

    EditorManager editorManager(engine);

    juce::StreamingSocket listener;
    if (! listener.createListener(port, "127.0.0.1"))
    {
        std::cerr << "cannot listen on 127.0.0.1:" << port << std::endl;
        return 7;
    }

    std::cout << "ipc_ready port=" << port
              << " sample_rate=" << engine.sampleRate()
              << " block_size=" << engine.blockSize()
              << " tracks=" << engine.trackCount()
              << std::endl;
    std::cout.flush();

    auto makeResponse = [](const juce::var& id, const juce::var& result)
    {
        auto* object = new juce::DynamicObject();
        object->setProperty("jsonrpc", "2.0");
        object->setProperty("id", id);
        object->setProperty("result", result);
        return juce::JSON::toString(juce::var(object), true) + "\n";
    };

    auto makeError = [](const juce::var& id, int code, const juce::String& message)
    {
        auto* error = new juce::DynamicObject();
        error->setProperty("code", code);
        error->setProperty("message", message);
        auto* object = new juce::DynamicObject();
        object->setProperty("jsonrpc", "2.0");
        object->setProperty("id", id);
        object->setProperty("error", juce::var(error));
        return juce::JSON::toString(juce::var(object), true) + "\n";
    };

    auto resolveEffectTargetIndex = [&engine](const juce::var& params,
                                              const juce::String& target,
                                              juce::String& error) -> int
    {
        if (target == "master_effect")
            return -1;
        if (target == "bus_effect")
        {
            if (params.hasProperty("bus"))
            {
                const auto busName = params.getProperty("bus", {}).toString();
                const auto index = engine.busIndexForName(busName);
                if (index < 0)
                    error = "bus not found: " + busName;
                return index;
            }
            if (params.hasProperty("track"))
            {
                const auto index = (int) params.getProperty("track", 0);
                if (index < 0 || index >= engine.busCount())
                    error = "bus index out of range";
                return index;
            }
            error = "bus_effect requires bus or track (bus index)";
            return -1;
        }
        return (int) params.getProperty("track", 0);
    };

    std::atomic<juce::int64> revision { 0 };
    std::atomic<bool> running { true };

    auto parseNotes = [&engine, sampleRate](const juce::var& value,
                                             std::vector<tsov::MixNote>& notes,
                                             juce::String& error) -> bool
    {
        auto* array = value.getArray();
        if (array == nullptr)
        {
            error = "notes must be an array";
            return false;
        }

        const auto sr = engine.sampleRate() > 0.0 ? engine.sampleRate() : sampleRate;
        for (const auto& item : *array)
        {
            auto* note = item.getDynamicObject();
            if (note == nullptr)
            {
                error = "note must be an object";
                return false;
            }

            const auto start = (double) item.getProperty("start", 0.0);
            const auto end = (double) item.getProperty("end", 0.0);
            const auto pitchValue = item.getProperty("pitch_midi", item.getProperty("note", 60));
            const auto pitch = (int) pitchValue;
            const auto velocity = (double) item.getProperty("velocity", 0.8);
            if (start < 0.0 || end <= start || pitch < 0 || pitch > 127)
            {
                error = "invalid note (start/end/pitch)";
                return false;
            }

            tsov::MixNote out;
            out.startSample = (juce::int64) std::llround(start * sr);
            out.endSample = (juce::int64) std::llround(end * sr);
            out.note = pitch;
            out.velocity = (float) juce::jlimit(0.0, 1.0, velocity);
            notes.push_back(out);
        }

        std::stable_sort(notes.begin(), notes.end(), [](const tsov::MixNote& a, const tsov::MixNote& b)
        {
            return a.startSample < b.startSample;
        });
        return true;
    };

    auto applyGraph = [&engine, &parseNotes, sampleRate](const juce::var& graphValue,
                                                         juce::String& error) -> bool
    {
        auto* graph = graphValue.getDynamicObject();
        if (graph == nullptr)
        {
            error = "graph must be an object";
            return false;
        }
        auto* tracks = graph->getProperty("tracks").getArray();
        if (tracks == nullptr)
        {
            error = "graph.tracks must be an array";
            return false;
        }
        if (tracks->size() > engine.trackCount())
        {
            error = "graph has more tracks than the sidecar manifest (restart required)";
            return false;
        }

        auto graphTempo = engine.getTempoBpm();
        auto graphTimeSigNum = engine.getTimeSignatureNumerator();
        auto graphTimeSigDen = engine.getTimeSignatureDenominator();
        const auto hasGraphTempo = graph->hasProperty("tempo");
        const auto hasGraphTimeSignature = graph->hasProperty("time_signature");
        if (hasGraphTempo)
        {
            const auto tempoValue = graph->getProperty("tempo");
            if (! (tempoValue.isInt() || tempoValue.isInt64() || tempoValue.isDouble()))
            {
                error = "graph.tempo must be numeric";
                return false;
            }
            graphTempo = (double) tempoValue;
            if (! std::isfinite(graphTempo) || graphTempo <= 0.0)
            {
                error = "graph.tempo must be positive";
                return false;
            }
        }
        if (hasGraphTimeSignature)
        {
            if (! parseTimeSignature(graph->getProperty("time_signature").toString(),
                                     graphTimeSigNum,
                                     graphTimeSigDen))
            {
                error = "graph.time_signature must be N/D";
                return false;
            }
        }

        struct Prepared
        {
            int index = 0;
            std::vector<tsov::MixNote> notes;
            std::vector<tsov::MixPerfEvent> perfEvents;
            float gain = 1.0f;
            float pan = 0.0f;
            bool mute = false;
            bool hasBus = false;
            juce::String bus;
            bool hasSends = false;
            std::vector<tsov::MixEngine::SendSlot> sends;
            bool hasAutomation = false;
            tsov::MixAutomation automation;
            bool hasFolderGain = false;
            float folderGain = 1.0f;
            bool hasFolderAutomation = false;
            std::vector<tsov::MixCurvePoint> folderAutomation;
        };
        const auto sr = engine.sampleRate() > 0.0 ? engine.sampleRate() : sampleRate;
        std::vector<Prepared> prepared;
        for (int i = 0; i < tracks->size(); ++i)
        {
            auto* track = (*tracks)[i].getDynamicObject();
            if (track == nullptr)
            {
                error = "graph.tracks[] must be objects";
                return false;
            }
            Prepared item;
            item.index = i;
            const auto trackValue = (*tracks)[i];
            if (! parseNotes(trackValue.getProperty("notes", juce::var()), item.notes, error))
                return false;
            if (! parsePerfEvents(trackValue.getProperty("perf_events", {}),
                                  item.perfEvents, sr, error))
                return false;
            const auto info = engine.trackInfo(i);
            item.gain = (float) (double) trackValue.getProperty("gain", info.gain);
            item.pan = (float) (double) trackValue.getProperty("pan", info.pan);
            item.mute = (bool) trackValue.getProperty("mute", info.mute);
            item.hasBus = track->hasProperty("bus");
            if (item.hasBus)
                item.bus = trackValue.getProperty("bus", {}).toString();
            item.hasSends = track->hasProperty("sends");
            if (item.hasSends
                && ! parseSends(trackValue.getProperty("sends", {}), item.sends,
                                "graph.tracks[" + juce::String(i) + "].sends", error))
                return false;
            item.hasAutomation = track->hasProperty("automation");
            if (item.hasAutomation
                && ! parseAutomation(trackValue.getProperty("automation", {}), item.automation,
                                     sr,
                                     "graph.tracks[" + juce::String(i) + "].automation",
                                     error))
                return false;
            item.hasFolderGain = track->hasProperty("folder_gain");
            if (item.hasFolderGain)
            {
                const auto folderValue = trackValue.getProperty("folder_gain", {});
                if (! varIsNumeric(folderValue)
                    || ! std::isfinite((double) folderValue))
                {
                    error = "graph.tracks[" + juce::String(i) + "].folder_gain must be numeric";
                    return false;
                }
                item.folderGain = juce::jlimit(0.0f, 2.0f, (float) (double) folderValue);
            }
            item.hasFolderAutomation = track->hasProperty("folder_automation");
            if (item.hasFolderAutomation
                && ! parseFolderAutomation(trackValue.getProperty("folder_automation", {}),
                                           item.folderAutomation,
                                           sr,
                                           "graph.tracks[" + juce::String(i) + "].folder_automation",
                                           error))
                return false;
            prepared.push_back(std::move(item));
        }

        if (graph->hasProperty("buses"))
        {
            auto* graphBuses = graph->getProperty("buses").getArray();
            if (graphBuses == nullptr)
            {
                error = "graph.buses must be an array";
                return false;
            }
            for (int i = 0; i < graphBuses->size(); ++i)
            {
                auto* busObject = (*graphBuses)[i].getDynamicObject();
                if (busObject == nullptr)
                {
                    error = "graph.buses[] must be objects";
                    return false;
                }
                const auto name = busObject->getProperty("name").toString().trim();
                if (name.isEmpty() || name == "master")
                {
                    error = "graph.buses[" + juce::String(i) + "] has an invalid name";
                    return false;
                }

                auto busIndex = engine.busIndexForName(name);
                if (busIndex < 0)
                    busIndex = engine.addBus(name);
                if (busIndex < 0)
                {
                    error = "could not add graph bus: " + name;
                    return false;
                }

                const auto current = engine.busInfo(busIndex);
                auto gain = current.gain;
                auto pan = current.pan;
                if (busObject->hasProperty("gain"))
                {
                    const auto value = busObject->getProperty("gain");
                    if (! varIsNumeric(value) || ! std::isfinite((double) value))
                    {
                        error = "graph.buses[" + juce::String(i) + "].gain must be numeric";
                        return false;
                    }
                    gain = juce::jlimit(0.0f, 2.0f, (float) (double) value);
                }
                if (busObject->hasProperty("pan"))
                {
                    const auto value = busObject->getProperty("pan");
                    if (! varIsNumeric(value) || ! std::isfinite((double) value))
                    {
                        error = "graph.buses[" + juce::String(i) + "].pan must be numeric";
                        return false;
                    }
                    pan = juce::jlimit(-1.0f, 1.0f, (float) (double) value);
                }
                const auto mute = busObject->hasProperty("mute")
                                ? (bool) busObject->getProperty("mute")
                                : current.mute;
                tsov::MixAutomation automation;
                const auto hasAutomation = busObject->hasProperty("automation");
                if (hasAutomation
                    && ! parseAutomation(busObject->getProperty("automation"), automation,
                                         sr,
                                         "graph.buses[" + juce::String(i) + "].automation",
                                         error))
                    return false;
                engine.setBusMix(name, gain, pan, mute,
                                 hasAutomation ? &automation : nullptr);
            }
        }

        for (const auto& item : prepared)
        {
            engine.setNotes(item.index, item.notes, item.perfEvents);
            engine.setTrackGain(item.index, item.gain);
            engine.setTrackPan(item.index, item.pan);
            engine.setTrackMute(item.index, item.mute);

            if (item.hasBus || item.hasSends)
            {
                const auto current = engine.trackMixInfo(item.index);
                engine.setTrackRouting(item.index,
                                       item.hasBus ? item.bus : current.busName,
                                       item.hasSends ? item.sends : current.sends);
            }
            if (item.hasAutomation || item.hasFolderGain || item.hasFolderAutomation)
            {
                const auto current = engine.trackMixInfo(item.index);
                engine.setTrackAutomation(
                    item.index,
                    item.hasAutomation ? item.automation : current.automation,
                    item.hasFolderGain ? item.folderGain : current.folderGain,
                    item.hasFolderAutomation ? item.folderAutomation : current.folderAutomation);
            }
        }
        for (int i = (int) prepared.size(); i < engine.trackCount(); ++i)
            engine.setNotes(i, {});

        if (graph->hasProperty("master"))
        {
            auto* master = graph->getProperty("master").getDynamicObject();
            if (master == nullptr)
            {
                error = "graph.master must be an object";
                return false;
            }
            const auto current = engine.masterMixInfo();
            auto gain = current.gain;
            auto pan = current.pan;
            if (master->hasProperty("gain"))
            {
                const auto value = master->getProperty("gain");
                if (! varIsNumeric(value) || ! std::isfinite((double) value))
                {
                    error = "graph.master.gain must be numeric";
                    return false;
                }
                gain = juce::jlimit(0.0f, 2.0f, (float) (double) value);
            }
            if (master->hasProperty("pan"))
            {
                const auto value = master->getProperty("pan");
                if (! varIsNumeric(value) || ! std::isfinite((double) value))
                {
                    error = "graph.master.pan must be numeric";
                    return false;
                }
                pan = juce::jlimit(-1.0f, 1.0f, (float) (double) value);
            }
            tsov::MixAutomation automation;
            const auto hasAutomation = master->hasProperty("automation");
            if (hasAutomation
                && ! parseAutomation(master->getProperty("automation"), automation,
                                     sr, "graph.master.automation", error))
                return false;
            engine.setMasterMix(gain, pan, hasAutomation ? &automation : nullptr);
        }
        if (hasGraphTempo || hasGraphTimeSignature)
            engine.setTempoAndSignature(graphTempo, graphTimeSigNum, graphTimeSigDen);
        return true;
    };

    auto applyOps = [&engine, &parseNotes, sampleRate](const juce::var& opsValue,
                                                       juce::String& error) -> bool
    {
        auto* ops = opsValue.getArray();
        if (ops == nullptr)
        {
            error = "ops must be an array";
            return false;
        }
        for (const auto& opValue : *ops)
        {
            auto* op = opValue.getDynamicObject();
            if (op == nullptr)
            {
                error = "op must be an object";
                return false;
            }
            const auto kind = opValue.getProperty("op", juce::var()).toString();
            const auto sr = engine.sampleRate() > 0.0 ? engine.sampleRate() : sampleRate;

            if (kind == "set_notes")
            {
                const auto trackIndex = (int) opValue.getProperty("track", 0);
                if (trackIndex < 0 || trackIndex >= engine.trackCount())
                {
                    error = "track index out of range";
                    return false;
                }
                std::vector<tsov::MixNote> notes;
                if (! parseNotes(opValue.getProperty("notes", juce::var()), notes, error))
                    return false;
                std::vector<tsov::MixPerfEvent> perfEvents;
                if (! parsePerfEvents(opValue.getProperty("perf_events", {}),
                                      perfEvents, sr, error))
                    return false;
                engine.setNotes(trackIndex, std::move(notes), std::move(perfEvents));
            }
            else if (kind == "set_track_mix")
            {
                const auto trackIndex = (int) opValue.getProperty("track", 0);
                if (trackIndex < 0 || trackIndex >= engine.trackCount())
                {
                    error = "track index out of range";
                    return false;
                }
                const auto info = engine.trackInfo(trackIndex);
                if (op->hasProperty("gain"))
                    engine.setTrackGain(trackIndex, (float) (double) opValue.getProperty("gain", info.gain));
                if (op->hasProperty("pan"))
                    engine.setTrackPan(trackIndex, (float) (double) opValue.getProperty("pan", info.pan));
                if (op->hasProperty("mute"))
                    engine.setTrackMute(trackIndex, (bool) opValue.getProperty("mute", info.mute));

                if (op->hasProperty("bus") || op->hasProperty("sends"))
                {
                    const auto current = engine.trackMixInfo(trackIndex);
                    std::vector<tsov::MixEngine::SendSlot> sends = current.sends;
                    if (op->hasProperty("sends")
                        && ! parseSends(opValue.getProperty("sends", {}), sends,
                                        "set_track_mix.sends", error))
                        return false;
                    engine.setTrackRouting(
                        trackIndex,
                        op->hasProperty("bus")
                            ? opValue.getProperty("bus", {}).toString()
                            : current.busName,
                        std::move(sends));
                }

                if (op->hasProperty("automation")
                    || op->hasProperty("folder_gain")
                    || op->hasProperty("folder_automation"))
                {
                    const auto current = engine.trackMixInfo(trackIndex);
                    tsov::MixAutomation automation = current.automation;
                    if (op->hasProperty("automation")
                        && ! parseAutomation(opValue.getProperty("automation", {}), automation,
                                             sr, "set_track_mix.automation", error))
                        return false;

                    auto folderGain = current.folderGain;
                    if (op->hasProperty("folder_gain"))
                    {
                        const auto folderValue = opValue.getProperty("folder_gain", {});
                        if (! varIsNumeric(folderValue)
                            || ! std::isfinite((double) folderValue))
                        {
                            error = "set_track_mix.folder_gain must be numeric";
                            return false;
                        }
                        folderGain = juce::jlimit(0.0f, 2.0f, (float) (double) folderValue);
                    }

                    auto folderAutomation = current.folderAutomation;
                    if (op->hasProperty("folder_automation")
                        && ! parseFolderAutomation(opValue.getProperty("folder_automation", {}),
                                                   folderAutomation,
                                                   sr,
                                                   "set_track_mix.folder_automation",
                                                   error))
                        return false;
                    engine.setTrackAutomation(trackIndex, std::move(automation),
                                              folderGain, std::move(folderAutomation));
                }
            }
            else if (kind == "set_bus_mix")
            {
                int busIndex = -1;
                if (op->hasProperty("bus"))
                {
                    busIndex = engine.busIndexForName(opValue.getProperty("bus", {}).toString());
                    if (busIndex < 0)
                    {
                        error = "bus not found";
                        return false;
                    }
                }
                else if (op->hasProperty("index"))
                {
                    busIndex = (int) opValue.getProperty("index", -1);
                }
                else
                {
                    error = "set_bus_mix requires bus or index";
                    return false;
                }
                if (busIndex < 0 || busIndex >= engine.busCount())
                {
                    error = "bus index out of range";
                    return false;
                }

                const auto current = engine.busInfo(busIndex);
                auto gain = current.gain;
                auto pan = current.pan;
                auto mute = current.mute;
                if (op->hasProperty("gain"))
                {
                    const auto value = opValue.getProperty("gain", {});
                    if (! varIsNumeric(value) || ! std::isfinite((double) value))
                    {
                        error = "set_bus_mix.gain must be numeric";
                        return false;
                    }
                    gain = juce::jlimit(0.0f, 2.0f, (float) (double) value);
                }
                if (op->hasProperty("pan"))
                {
                    const auto value = opValue.getProperty("pan", {});
                    if (! varIsNumeric(value) || ! std::isfinite((double) value))
                    {
                        error = "set_bus_mix.pan must be numeric";
                        return false;
                    }
                    pan = juce::jlimit(-1.0f, 1.0f, (float) (double) value);
                }
                if (op->hasProperty("mute"))
                    mute = (bool) opValue.getProperty("mute", false);

                tsov::MixAutomation automation;
                const auto hasAutomation = op->hasProperty("automation");
                if (hasAutomation
                    && ! parseAutomation(opValue.getProperty("automation", {}), automation,
                                         sr, "set_bus_mix.automation", error))
                    return false;
                engine.setBusMix(current.name, gain, pan, mute,
                                 hasAutomation ? &automation : nullptr);
            }
            else if (kind == "set_master_mix")
            {
                const auto current = engine.masterMixInfo();
                auto gain = current.gain;
                auto pan = current.pan;
                if (op->hasProperty("gain"))
                {
                    const auto value = opValue.getProperty("gain", {});
                    if (! varIsNumeric(value) || ! std::isfinite((double) value))
                    {
                        error = "set_master_mix.gain must be numeric";
                        return false;
                    }
                    gain = juce::jlimit(0.0f, 2.0f, (float) (double) value);
                }
                if (op->hasProperty("pan"))
                {
                    const auto value = opValue.getProperty("pan", {});
                    if (! varIsNumeric(value) || ! std::isfinite((double) value))
                    {
                        error = "set_master_mix.pan must be numeric";
                        return false;
                    }
                    pan = juce::jlimit(-1.0f, 1.0f, (float) (double) value);
                }
                tsov::MixAutomation automation;
                const auto hasAutomation = op->hasProperty("automation");
                if (hasAutomation
                    && ! parseAutomation(opValue.getProperty("automation", {}), automation,
                                         sr, "set_master_mix.automation", error))
                    return false;
                engine.setMasterMix(gain, pan, hasAutomation ? &automation : nullptr);
            }
            else
            {
                error = "unsupported op: " + kind;
                return false;
            }
        }
        return true;
    };

    std::thread serverThread([&]
    {
        while (running.load())
        {
            if (listener.waitUntilReady(true, 100) != 1)
                continue;

            std::unique_ptr<juce::StreamingSocket> client(listener.waitForNextConnection());
            if (client == nullptr)
                continue;

            std::string pending;
            while (running.load() && client->isConnected())
            {
                if (client->waitUntilReady(true, 100) != 1)
                    continue;

                char buffer[4096];
                const auto bytes = client->read(buffer, (int) sizeof(buffer), false);
                if (bytes <= 0)
                    break;
                pending.append(buffer, (size_t) bytes);

                size_t newline = 0;
                while ((newline = pending.find('\n')) != std::string::npos)
                {
                    auto line = juce::String(pending.substr(0, newline)).trim();
                    pending.erase(0, newline + 1);
                    if (line.isEmpty())
                        continue;

                    const auto message = juce::JSON::parse(line);
                    auto* object = message.getDynamicObject();
                    if (object == nullptr)
                    {
                        const auto response = makeError({}, -32700, "parse error");
                        client->write(response.toRawUTF8(), response.getNumBytesAsUTF8());
                        continue;
                    }

                    const auto id = object->getProperty("id");
                    const auto method = object->getProperty("method").toString();
                    const auto params = object->getProperty("params");
                    juce::String response;

                    if (method == "hello")
                    {
                        const auto protocol = (int) params.getProperty("protocol", 0);
                        if (protocol != 0)
                        {
                            response = makeError(id, -32000, "protocol mismatch");
                        }
                        else
                        {
                            auto* result = new juce::DynamicObject();
                            result->setProperty("protocol", 0);
                            result->setProperty("host", "tsov-host");
                            result->setProperty("version", "0.1.0");
                            result->setProperty("sampleRate", engine.sampleRate());
                            result->setProperty("blockSize", engine.blockSize());
                            result->setProperty("outputLatencySamples", engine.outputLatencySamples());
                            result->setProperty("tracks", engine.trackCount());
                            result->setProperty("revision", revision.load());
                            response = makeResponse(id, juce::var(result));
                        }
                    }
                    else if (method == "state")
                    {
                        auto* result = new juce::DynamicObject();
                        result->setProperty("playhead", (juce::int64) engine.playheadSamples());
                        result->setProperty("playing", engine.isPlaying());
                        result->setProperty("xruns", engine.xrunCount());
                        result->setProperty("recording", engine.isRecording());
                        result->setProperty("recordedFrames", (juce::int64) engine.recordedFrames());
                        result->setProperty("recordDropouts", engine.recordingDropouts());
                        result->setProperty("sampleRate", engine.sampleRate());
                        result->setProperty("blockSize", engine.blockSize());
                        result->setProperty("outputLatencySamples", engine.outputLatencySamples());
                        result->setProperty("loopStart", (juce::int64) engine.loopStartSamples());
                        result->setProperty("loopEnd", (juce::int64) engine.loopEndSamples());
                        result->setProperty("masterPeak", engine.masterPeak());
                        result->setProperty("masterPeakL", engine.masterPeakL());
                        result->setProperty("masterPeakR", engine.masterPeakR());
                        result->setProperty("inputPeak", engine.inputPeak());
                        result->setProperty("revision", revision.load());

                        juce::Array<juce::var> tracks;
                        for (int i = 0; i < engine.trackCount(); ++i)
                        {
                            const auto info = engine.trackInfo(i);
                            auto* track = new juce::DynamicObject();
                            track->setProperty("name", info.name);
                            track->setProperty("peak", engine.trackPeak(i));
                            track->setProperty("notes", info.noteCount);
                            track->setProperty("gain", info.gain);
                            track->setProperty("pan", info.pan);
                            track->setProperty("mute", info.mute);
                            tracks.add(juce::var(track));
                        }
                        result->setProperty("tracks", tracks);
                        result->setProperty("editor", editorManager.statusObject());
                        response = makeResponse(id, juce::var(result));
                    }
                    else if (method == "load_graph")
                    {
                        juce::String uiError;
                        const auto ran = runOnMessageThread([&]
                        {
                            const auto current = revision.load();
                            const auto expected = (juce::int64) params.getProperty("revision", current + 1);
                            if (expected < current)
                            {
                                response = makeError(id, -32001,
                                                     "stale revision: current=" + juce::String(current));
                                return;
                            }

                            juce::String graphError;
                            const auto graph = params.getProperty("graph", juce::var());
                            if (! applyGraph(graph, graphError))
                            {
                                response = makeError(id, -32602, graphError);
                                return;
                            }

                            revision.store(juce::jmax(current + 1, expected));
                            auto* result = new juce::DynamicObject();
                            result->setProperty("ok", true);
                            result->setProperty("revision", revision.load());
                            result->setProperty("tracks", engine.trackCount());
                            response = makeResponse(id, juce::var(result));
                        }, uiError);
                        if (! ran)
                            response = makeError(id, -32603, "message thread: " + uiError);
                    }
                    else if (method == "patch")
                    {
                        juce::String uiError;
                        const auto ran = runOnMessageThread([&]
                        {
                            const auto current = revision.load();
                            const auto expected = (juce::int64) params.getProperty("revision", current);
                            if (expected != current)
                            {
                                response = makeError(id, -32001,
                                                     "stale revision: expected=" + juce::String(expected)
                                                     + " current=" + juce::String(current));
                                return;
                            }

                            juce::String opError;
                            if (! applyOps(params.getProperty("ops", juce::var()), opError))
                            {
                                response = makeError(id, -32602, opError);
                                return;
                            }

                            revision.fetch_add(1);
                            auto* result = new juce::DynamicObject();
                            result->setProperty("ok", true);
                            result->setProperty("revision", revision.load());
                            response = makeResponse(id, juce::var(result));
                        }, uiError);
                        if (! ran)
                            response = makeError(id, -32603, "message thread: " + uiError);
                    }
                    else if (method == "transport")
                    {
                        const auto action = params.getProperty(juce::Identifier("action"), {}).toString();
                        auto* result = new juce::DynamicObject();
                        if (action == "play")
                        {
                            engine.resume();
                            result->setProperty("ok", true);
                        }
                        else if (action == "stop")
                        {
                            engine.stop();
                            result->setProperty("ok", true);
                            result->setProperty("playhead", (juce::int64) engine.playheadSamples());
                        }
                        else if (action == "pause")
                        {
                            engine.pause();
                            result->setProperty("ok", true);
                            result->setProperty("playhead", (juce::int64) engine.playheadSamples());
                        }
                        else if (action == "metronome")
                        {
                            const auto enabled = (bool) params.getProperty("enabled", false);
                            auto tempo = -1.0;
                            auto num = -1;
                            auto den = -1;

                            if (params.hasProperty("tempo"))
                            {
                                const auto tempoValue = params.getProperty("tempo", juce::var());
                                if (! (tempoValue.isInt() || tempoValue.isInt64() || tempoValue.isDouble()))
                                {
                                    response = makeError(id, -32602, "metronome tempo must be numeric");
                                }
                                else
                                {
                                    tempo = (double) tempoValue;
                                    if (! std::isfinite(tempo) || tempo <= 0.0)
                                        response = makeError(id, -32602, "metronome tempo must be positive");
                                }
                            }

                            if (response.isEmpty() && params.hasProperty("time_signature"))
                            {
                                if (! parseTimeSignature(params.getProperty("time_signature", juce::var()).toString(), num, den))
                                    response = makeError(id, -32602, "metronome time_signature must be N/D");
                            }

                            if (response.isEmpty())
                            {
                                engine.setMetronome(enabled, tempo, num, den);
                                result->setProperty("ok", true);
                                result->setProperty("enabled", engine.isMetronomeEnabled());
                                result->setProperty("tempo", engine.getTempoBpm());
                                result->setProperty("time_signature",
                                                    juce::String(engine.getTimeSignatureNumerator())
                                                    + "/"
                                                    + juce::String(engine.getTimeSignatureDenominator()));
                            }
                        }
                        else if (action == "seek")
                        {
                            const auto position = (juce::int64) params.getProperty("position", 0);
                            engine.seek(position);
                            result->setProperty("ok", true);
                        }
                        else if (action == "loop")
                        {
                            const auto start = (juce::int64) params.getProperty("start", 0);
                            const auto end = (juce::int64) params.getProperty("end", 0);
                            if (end > start)
                                engine.setLoop(start, end);
                            else
                                engine.clearLoop();
                            result->setProperty("ok", true);
                        }
                        else if (action == "release_device")
                        {
                            juce::String uiError;
                            const auto ran = runOnMessageThread([&]
                            {
                                engine.stop();
                                engine.releaseDevice();
                            }, uiError);
                            if (ran)
                            {
                                result->setProperty("ok", true);
                                result->setProperty("device_released", true);
                            }
                            else
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                        }
                        else if (action == "acquire_device")
                        {
                            juce::String openError;
                            bool opened = false;
                            juce::String uiError;
                            const auto ran = runOnMessageThread([&]
                            {
                                opened = engine.openDevice(openError);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else
                            {
                                result->setProperty("ok", opened);
                                if (! opened)
                                    result->setProperty("error", openError);
                                else
                                {
                                    result->setProperty("sampleRate", engine.sampleRate());
                                    result->setProperty("blockSize", engine.blockSize());
                                    result->setProperty("outputLatencySamples", engine.outputLatencySamples());
                                }
                            }
                        }
                        else
                        {
                            response = makeError(id, -32602, "unsupported transport action");
                        }
                        if (response.isEmpty())
                            response = makeResponse(id, juce::var(result));
                    }
                    else if (method == "record_start")
                    {
                        const auto path = params.getProperty("path", {}).toString();
                        const auto channels = (int) params.getProperty("channels", 1);
                        if (path.isEmpty())
                        {
                            response = makeError(id, -32602, "record path required");
                        }
                        else
                        {
                            bool ok = false;
                            juce::String recordError;
                            juce::String uiError;
                            const auto ran = runOnMessageThread([&]
                            {
                                ok = engine.startRecording(juce::File(path), channels, recordError);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", ok);
                                result->setProperty("path", path);
                                if (! ok)
                                    result->setProperty("error", recordError);
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "record_stop")
                    {
                        juce::String uiError;
                        const auto ran = runOnMessageThread([&]
                        {
                            engine.stopRecording();
                        }, uiError);
                        if (! ran)
                        {
                            response = makeError(id, -32603, "message thread: " + uiError);
                        }
                        else
                        {
                            auto* result = new juce::DynamicObject();
                            result->setProperty("ok", true);
                            result->setProperty("recordedFrames", (juce::int64) engine.recordedFrames());
                            result->setProperty("dropouts", engine.recordingDropouts());
                            response = makeResponse(id, juce::var(result));
                        }
                    }
                    else if (method == "record_status")
                    {
                        auto* result = new juce::DynamicObject();
                        result->setProperty("recording", engine.isRecording());
                        result->setProperty("recordedFrames", (juce::int64) engine.recordedFrames());
                        result->setProperty("dropouts", engine.recordingDropouts());
                        result->setProperty("inputPeak", engine.inputPeak());
                        response = makeResponse(id, juce::var(result));
                    }
                    else if (method == "open_editor")
                    {
                        const auto target = params.getProperty("target", {}).toString().toLowerCase();
                        const auto fxIndex = (int) params.getProperty("fx_index", 0);
                        const auto statePath = params.getProperty("state_path", {}).toString();
                        juce::String targetError;
                        const auto trackIndex = resolveEffectTargetIndex(params, target, targetError);
                        EditorManager::OpenResult opened;
                        juce::String uiError;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            const auto ran = runOnMessageThread([&]
                            {
                                opened = editorManager.open(target, trackIndex, fxIndex, statePath);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else if (! opened.ok)
                            {
                                response = makeError(id, -32602, opened.error);
                            }
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("already_open", opened.alreadyOpen);
                                result->setProperty("plugin", opened.plugin);
                                result->setProperty("state_path", opened.statePath);
                                result->setProperty("window_count", opened.windowCount);
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "close_editor")
                    {
                        const auto target = params.getProperty("target", {}).toString().toLowerCase();
                        juce::String targetError;
                        const auto trackIndex = target == "bus_effect"
                            ? resolveEffectTargetIndex(params, target, targetError)
                            : (int) params.getProperty("track", -1);
                        const auto fxIndex = (int) params.getProperty("fx_index", -1);
                        const auto all = (bool) params.getProperty("all", false);
                        int closed = 0;
                        juce::String uiError;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            const auto ran = runOnMessageThread([&]
                            {
                                closed = editorManager.close(target, trackIndex, fxIndex, all);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("closed", closed);
                                result->setProperty("window_count", (int) editorManager.statusObject()
                                                                     .getProperty("count", 0));
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "editor_status")
                    {
                        juce::var editorStatus;
                        juce::String uiError;
                        const auto ran = runOnMessageThread([&]
                        {
                            editorStatus = editorManager.statusObject();
                        }, uiError);
                        response = ran
                            ? makeResponse(id, editorStatus)
                            : makeError(id, -32603, "message thread: " + uiError);
                    }
                    else if (method == "apply_params")
                    {
                        const auto target = params.getProperty("target", {}).toString().toLowerCase();
                        const auto fxIndex = (int) params.getProperty("fx_index", 0);
                        const auto values = params.getProperty(juce::Identifier("params"), {});
                        juce::String targetError;
                        const auto trackIndex = resolveEffectTargetIndex(params, target, targetError);
                        juce::String pluginName;
                        juce::String uiError;
                        auto builtinApplied = false;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            const auto ran = runOnMessageThread([&]
                            {
                                juce::String builtinError;
                                if (engine.setBuiltinEffectParams(target, trackIndex, fxIndex, values, builtinError))
                                {
                                    pluginName = "builtin";
                                    builtinApplied = true;
                                    return;
                                }
                                if (builtinError.isNotEmpty())
                                {
                                    uiError = builtinError;
                                    return;
                                }

                                juce::String outName;
                                auto* plugin = engine.findPlugin(target, trackIndex, fxIndex, &outName);
                                if (plugin == nullptr)
                                {
                                    uiError = "plugin not found";
                                    return;
                                }
                                pluginName = outName;
                                juce::String paramsError;
                                if (! tsov::PluginHost::applyParams(*plugin, values, paramsError))
                                    uiError = paramsError;
                            }, uiError);
                            if (! ran)
                                response = makeError(id, -32603, "message thread: " + uiError);
                            else if (uiError.isNotEmpty())
                                response = makeError(id, -32602, uiError);
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("plugin", pluginName);
                                result->setProperty("builtin", builtinApplied);
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "save_state")
                    {
                        const auto target = params.getProperty("target", {}).toString().toLowerCase();
                        const auto fxIndex = (int) params.getProperty("fx_index", 0);
                        const auto path = params.getProperty("path", {}).toString();
                        juce::String targetError;
                        const auto trackIndex = resolveEffectTargetIndex(params, target, targetError);
                        juce::String pluginName;
                        juce::String uiError;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            const auto ran = runOnMessageThread([&]
                            {
                                if (path.isEmpty())
                                {
                                    uiError = "state path required";
                                    return;
                                }
                                juce::String outName;
                                auto* plugin = engine.findPlugin(target, trackIndex, fxIndex, &outName);
                                if (plugin == nullptr)
                                {
                                    uiError = "plugin not found";
                                    return;
                                }
                                pluginName = outName;
                                juce::String saveError;
                                if (! tsov::PluginHost::saveState(*plugin, juce::File(path), saveError))
                                    uiError = saveError;
                            }, uiError);
                            if (! ran)
                                response = makeError(id, -32603, "message thread: " + uiError);
                            else if (uiError.isNotEmpty())
                                response = makeError(id, -32602, uiError);
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("plugin", pluginName);
                                result->setProperty("path", path);
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "load_state")
                    {
                        const auto target = params.getProperty("target", {}).toString().toLowerCase();
                        const auto fxIndex = (int) params.getProperty("fx_index", 0);
                        const auto path = params.getProperty("path", {}).toString();
                        juce::String targetError;
                        const auto trackIndex = resolveEffectTargetIndex(params, target, targetError);
                        juce::String pluginName;
                        juce::String uiError;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            const auto ran = runOnMessageThread([&]
                            {
                                if (path.isEmpty())
                                {
                                    uiError = "state path required";
                                    return;
                                }
                                juce::String outName;
                                auto* plugin = engine.findPlugin(target, trackIndex, fxIndex, &outName);
                                if (plugin == nullptr)
                                {
                                    uiError = "plugin not found";
                                    return;
                                }
                                pluginName = outName;
                                juce::String loadError;
                                if (! tsov::PluginHost::loadState(*plugin, juce::File(path), loadError))
                                    uiError = loadError;
                            }, uiError);
                            if (! ran)
                                response = makeError(id, -32603, "message thread: " + uiError);
                            else if (uiError.isNotEmpty())
                                response = makeError(id, -32602, uiError);
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("plugin", pluginName);
                                result->setProperty("path", path);
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "set_effect_bypass")
                    {
                        const auto target = params.getProperty("target", {}).toString().toLowerCase();
                        const auto fxIndex = (int) params.getProperty("fx_index", -1);
                        const auto bypass = (bool) params.getProperty("bypass", false);
                        juce::String targetError;
                        const auto trackIndex = resolveEffectTargetIndex(params, target, targetError);
                        bool ok = false;
                        juce::String uiError;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            const auto ran = runOnMessageThread([&]
                            {
                                ok = engine.setEffectBypass(target, trackIndex, fxIndex, bypass);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", ok);
                                result->setProperty("target", target);
                                result->setProperty("track", trackIndex);
                                result->setProperty("fx_index", fxIndex);
                                result->setProperty("bypass", bypass);
                                if (! ok)
                                    result->setProperty("error", "effect not found");
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "shutdown")
                    {
                        juce::String uiError;
                        const auto ran = runOnMessageThread([&]
                        {
                            editorManager.closeAll();
                            engine.stop();
                            engine.releaseDevice();
                            engine.close();
                            engine.clearTracks();
                            engine.clearBuses();
                            running.store(false);
                            listener.close();
                            juce::MessageManager::getInstance()->stopDispatchLoop();
                        }, uiError);

                        if (! ran)
                        {
                            response = makeError(id, -32603, "shutdown on message thread failed: " + uiError);
                            running.store(false);
                        }
                        else
                        {
                            auto* result = new juce::DynamicObject();
                            result->setProperty("ok", true);
                            response = makeResponse(id, juce::var(result));
                        }
                    }
                    else
                    {
                        response = makeError(id, -32601, "method not found");
                    }

                    if (response.isNotEmpty())
                        client->write(response.toRawUTF8(), response.getNumBytesAsUTF8());
                    if (! running.load())
                        break;
                }
            }
        }
    });

    juce::MessageManager::getInstance()->runDispatchLoop();

    running.store(false);
    listener.close();
    if (serverThread.joinable())
        serverThread.join();

    editorManager.closeAll();
    engine.close();
    engine.clearTracks();
    engine.clearBuses();

    std::cout << "ipc_shutdown=ok" << std::endl;
    std::cout.flush();
#if defined(_WIN32)
    // Same teardown guard as --plugin-editor: Kontakt's DLL detach can hang.
    ::TerminateProcess(::GetCurrentProcess(), 0);
#else
    std::_Exit(0);
#endif
    return 0;
}
} // namespace

int main(int argc, char** argv)
{
    bool selfTest = false;
    bool nullDevice = false;
    bool devices = false;
    bool run = false;
    bool scanVst3Flag = false;
    juce::String pluginTestPath;
    juce::String pluginLivePath;
    juce::String pluginEditorPath;
    juce::String mixTestPath;
    juce::String mixManifestPath;
    juce::String recordPath;
    juce::String statePath;
    int mixTracks = 2;
    double mixGain = 0.55;
    double crashAfter = 0.0;
    bool monitorInput = false;
    bool serve = false;
    int ipcPort = 8765;
    juce::String deviceSubstring;
    juce::String deviceTypeSubstring;
    double duration = 2.0;
    double toneHz = 0.0;
    double gain = 0.02;
    double sampleRate = 48000.0;
    int blockSize = 128;
    int inputChannels = 0;
    int testNote = 60;

    for (int i = 1; i < argc; ++i)
    {
        const std::string arg(argv[i]);
        if (arg == "--selftest") selfTest = true;
        else if (arg == "--list-devices") devices = true;
        else if (arg == "--run") run = true;
        else if (arg == "--scan-vst3") scanVst3Flag = true;
        else if (arg == "--plugin-test" && i + 1 < argc) pluginTestPath = juce::String(argv[++i]);
        else if (arg == "--plugin-live" && i + 1 < argc)
        {
            pluginLivePath = juce::String(argv[++i]);
            run = true;
        }
        else if (arg == "--plugin-editor" && i + 1 < argc)
            pluginEditorPath = juce::String(argv[++i]);
        else if (arg == "--mix-test" && i + 1 < argc)
            mixTestPath = juce::String(argv[++i]);
        else if (arg == "--mix-manifest" && i + 1 < argc) mixManifestPath = juce::String(argv[++i]);
        else if (arg == "--record" && i + 1 < argc) recordPath = juce::String(argv[++i]);
        else if (arg == "--state" && i + 1 < argc) statePath = juce::String(argv[++i]);
        else if (arg == "--tracks" && i + 1 < argc) mixTracks = std::stoi(argv[++i]);
        else if (arg == "--mix-gain" && i + 1 < argc) mixGain = std::stod(argv[++i]);
        else if (arg == "--crash-after" && i + 1 < argc) crashAfter = std::stod(argv[++i]);
        else if (arg == "--serve") serve = true;
        else if (arg == "--port" && i + 1 < argc) ipcPort = std::stoi(argv[++i]);
        else if (arg == "--monitor") monitorInput = true;
        else if (arg == "--input-channels" && i + 1 < argc) inputChannels = std::stoi(argv[++i]);
        else if (arg == "--device" && i + 1 < argc)
        {
            const std::string value(argv[++i]);
            if (value == "null") nullDevice = true;
            else deviceSubstring = juce::String(value);
        }
        else if (arg == "--device-type" && i + 1 < argc) deviceTypeSubstring = juce::String(argv[++i]);
        else if (arg == "--duration" && i + 1 < argc) duration = std::stod(argv[++i]);
        else if (arg == "--tone" && i + 1 < argc) toneHz = std::stod(argv[++i]);
        else if (arg == "--gain" && i + 1 < argc) gain = std::stod(argv[++i]);
        else if (arg == "--sample-rate" && i + 1 < argc) sampleRate = std::stod(argv[++i]);
        else if (arg == "--block-size" && i + 1 < argc) blockSize = std::stoi(argv[++i]);
        else if (arg == "--note" && i + 1 < argc) testNote = std::stoi(argv[++i]);
        else if (arg == "--version")
        {
            line("tsov-host 0.1.0 (JUCE " + juceVersion() + ")");
            return 0;
        }
        else if (arg == "--help" || arg == "-h")
        {
            printUsage();
            return 0;
        }
        else
        {
            std::cerr << "unknown argument: " << arg << std::endl;
            printUsage();
            return 2;
        }
    }

    if (duration <= 0.0 || sampleRate <= 0.0 || blockSize <= 0)
    {
        std::cerr << "duration/sample-rate/block-size must be positive" << std::endl;
        return 2;
    }

    if (selfTest)
        return runSelfTest(nullDevice);
    if (devices)
        return listDevices();
    if (scanVst3Flag)
        return scanVst3();
    if (pluginTestPath.isNotEmpty())
        return testPlugin(pluginTestPath, sampleRate, blockSize);
    if (pluginEditorPath.isNotEmpty())
        return runPluginEditor(pluginEditorPath, deviceSubstring, deviceTypeSubstring, duration, sampleRate, blockSize, testNote, statePath);
    if (mixTestPath.isNotEmpty() || mixManifestPath.isNotEmpty())
    {
        if (serve)
            return runIpcServer(mixManifestPath, ipcPort, nullDevice, deviceSubstring, deviceTypeSubstring, sampleRate, blockSize, mixGain, inputChannels, monitorInput);
        return runMixEngine(nullDevice, deviceSubstring, deviceTypeSubstring, mixTestPath, mixManifestPath, duration, sampleRate, blockSize, mixTracks, monitorInput, recordPath, mixGain, crashAfter);
    }
    if (run)
        return runEngine(nullDevice, deviceSubstring, deviceTypeSubstring, pluginLivePath, duration, toneHz, gain, sampleRate, blockSize, testNote, statePath);

    printUsage();
    return 2;
}
