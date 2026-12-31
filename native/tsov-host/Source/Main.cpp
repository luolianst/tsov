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
#include <deque>
#include <exception>
#include <functional>
#include <iostream>
#include <limits>
#include <map>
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
#include <shellapi.h>
#endif

namespace
{
void line(const juce::String& text)
{
    std::cout << text << std::endl;
}

#if defined(_WIN32)
// P138：Windows 上 main(int, char**) 的 argv 是 ANSI/GBK 字节，juce::String 按 UTF-8
// 解读会把中文路径变成乱码（manifest not found）。改用宽字符命令行还原 Unicode 参数。
std::vector<juce::String> commandLineArguments()
{
    std::vector<juce::String> args;
    int count = 0;
    LPWSTR* wideArgs = CommandLineToArgvW(GetCommandLineW(), &count);
    if (wideArgs != nullptr)
    {
        args.reserve((size_t) count);
        for (int i = 0; i < count; ++i)
            args.emplace_back(juce::String(wideArgs[i]));
        LocalFree(wideArgs);
    }
    return args;
}
#endif

struct ScopedPluginCacheCleanup
{
    ~ScopedPluginCacheCleanup()
    {
        tsov::PluginHost::clearCache();
    }
};

double ticksToMs(juce::int64 startTicks, juce::int64 endTicks)
{
    const auto ticksPerSecond = juce::Time::getHighResolutionTicksPerSecond();
    if (ticksPerSecond <= 0 || endTicks <= startTicks)
        return 0.0;
    return (double) (endTicks - startTicks) * 1000.0 / (double) ticksPerSecond;
}

struct StartupTrackTiming
{
    int index = 0;
    juce::String name;
    juce::String type;
    double ms = 0.0;
};

struct StartupTimingReport
{
    double totalMs = 0.0;
    double manifestMs = 0.0;
    double busesMs = 0.0;
    double tracksMs = 0.0;
    double masterEffectsMs = 0.0;
    double openMs = 0.0;
    std::vector<StartupTrackTiming> tracks;
};

struct MixEffectSpec
{
    juce::String type { "vst3" };
    juce::String uid;
    juce::String name;
    juce::String plugin;
    juce::String state;
    juce::String kind;
    juce::var params;
    uint64_t generation = 1;
    bool bypass = false;
};

struct MixTrackSpec
{
    juce::String type { "vst3" };
    juce::String uid;
    uint64_t generation = 1;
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
    juce::String uid;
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

bool readOptionalUid(const juce::DynamicObject& object,
                     const juce::String& context,
                     juce::String& outUid,
                     juce::String& error)
{
    if (! object.hasProperty("uid"))
        return true;

    const auto value = object.getProperty("uid");
    if (! value.isString())
    {
        error = context + ".uid must be a string";
        return false;
    }

    outUid = value.toString().trim();
    if (outUid.isEmpty())
    {
        error = context + ".uid must not be empty";
        return false;
    }
    return true;
}

bool readOptionalGeneration(const juce::DynamicObject& object,
                            const juce::String& context,
                            uint64_t& outGeneration,
                            juce::String& error)
{
    outGeneration = 1;
    if (! object.hasProperty("generation"))
        return true;

    const auto value = object.getProperty("generation");
    if (! (value.isInt() || value.isInt64() || value.isDouble()))
    {
        error = context + ".generation must be an integer";
        return false;
    }

    const auto numeric = (double) value;
    if (! std::isfinite(numeric)
        || numeric < 1.0
        || numeric > (double) std::numeric_limits<int64_t>::max()
        || std::floor(numeric) != numeric)
    {
        error = context + ".generation must be a positive integer";
        return false;
    }

    outGeneration = (uint64_t) numeric;
    return true;
}

bool validateUniqueMixIds(const std::vector<MixTrackSpec>& specs,
                          const std::vector<MixBusSpec>& busSpecs,
                          const std::vector<MixEffectSpec>& masterEffects,
                          juce::String& error)
{
    std::vector<juce::String> seen;
    const auto checkOwner = [&seen, &error](const juce::String& uid,
                                            const juce::String& context)
    {
        if (uid.isEmpty())
        {
            error = context + " has an empty uid";
            return false;
        }
        if (std::find(seen.begin(), seen.end(), uid) != seen.end())
        {
            error = "duplicate graph uid: " + uid;
            return false;
        }
        seen.push_back(uid);
        return true;
    };
    const auto checkEffects = [&checkOwner](const std::vector<MixEffectSpec>& effects,
                                            const juce::String& context)
    {
        for (int i = 0; i < (int) effects.size(); ++i)
            if (! checkOwner(effects[(size_t) i].uid,
                             context + "[" + juce::String(i) + "]"))
                return false;
        return true;
    };

    for (int i = 0; i < (int) specs.size(); ++i)
    {
        if (! checkOwner(specs[(size_t) i].uid,
                         "manifest item " + juce::String(i)))
            return false;
        if (! checkEffects(specs[(size_t) i].effects,
                           "manifest item " + juce::String(i) + ".effects"))
            return false;
    }
    for (int i = 0; i < (int) busSpecs.size(); ++i)
    {
        if (! checkOwner(busSpecs[(size_t) i].uid,
                         "manifest.buses[" + juce::String(i) + "]"))
            return false;
        if (! checkEffects(busSpecs[(size_t) i].effects,
                           "manifest.buses[" + juce::String(i) + "].effects"))
            return false;
    }
    return checkEffects(masterEffects, "master_effects");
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
                                const juce::String& ownerUid,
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
            if (! readOptionalUid(*object,
                                  context + "[" + juce::String(effectIndex) + "]",
                                  effect.uid,
                                  parseError))
                return false;
            if (effect.uid.isEmpty())
                effect.uid = "slot-" + ownerUid + "-" + juce::String(effectIndex);
            if (! readOptionalGeneration(*object,
                                         context + "[" + juce::String(effectIndex) + "]",
                                         effect.generation,
                                         parseError))
                return false;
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
        if (! readOptionalUid(*object,
                              "manifest item " + juce::String(index),
                              spec.uid,
                              error))
            return false;
        if (spec.uid.isEmpty())
            spec.uid = "trk-" + juce::String(index);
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
        else if (spec.type == "dormant")
        {
            // Zero-cost placeholder track awakened later via graph_patch(replace_track_source).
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
                           spec.uid,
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
            if (! readOptionalUid(*object,
                                  "manifest.buses[" + juce::String(busIndex) + "]",
                                  bus.uid,
                                  error))
                return false;
            if (bus.uid.isEmpty())
                bus.uid = "bus-" + juce::String(busIndex);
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
                               bus.uid,
                               error))
                return false;

            bus.gain = juce::jlimit(0.0, 2.0, bus.gain);
            bus.pan = juce::jlimit(-1.0, 1.0, bus.pan);
            busSpecs.push_back(std::move(bus));
        }
    }

    if (! parseEffects(masterEffectsValue, masterEffects, "master_effects", "master", error))
        return false;

    if (specs.empty() && ! allowEmpty)
    {
        error = "manifest has no tracks";
        return false;
    }
    return validateUniqueMixIds(specs, busSpecs, masterEffects, error);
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
        juce::StringArray warnings;
        if (! tsov::PluginHost::applyParams(instance, params, paramsError, &warnings))
        {
            error = context + " params failed: " + paramsError;
            return false;
        }
        for (const auto& w : warnings)
            std::cerr << context << " params warning: " << w << "\n";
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

bool assignTrackIdentity(tsov::MixEngine& engine,
                         int trackIndex,
                         const juce::String& uid,
                         juce::String& error)
{
    const auto snapshot = engine.currentSnapshot();
    if (snapshot == nullptr
        || trackIndex < 0
        || trackIndex >= (int) snapshot->tracks.size()
        || snapshot->tracks[(size_t) trackIndex] == nullptr)
    {
        error = "track identity target not found";
        return false;
    }

    snapshot->tracks[(size_t) trackIndex]->uid =
        uid.isNotEmpty() ? uid : "trk-" + juce::String(trackIndex);
    return true;
}

bool assignEffectIdentity(tsov::MixEngine& engine,
                          const juce::String& target,
                          int ownerIndex,
                          int effectIndex,
                          const MixEffectSpec& spec,
                          juce::String& error)
{
    auto pin = engine.pinPlugin(target, ownerIndex, effectIndex, error, false, 200);
    if (pin == nullptr || ! pin->isValid() || pin->getEffectSlot() == nullptr)
    {
        if (error.isEmpty())
            error = "staged effect identity target not found";
        return false;
    }

    auto& slot = *pin->getEffectSlot();
    slot.uid = spec.uid.isNotEmpty()
             ? spec.uid
             : "slot-" + target + "-" + juce::String(ownerIndex)
               + "-" + juce::String(effectIndex);
    slot.instanceGeneration = juce::jmax<uint64_t>(1, spec.generation);
    return true;
}

bool assignBusIdentity(tsov::MixEngine& engine,
                       int busIndex,
                       const juce::String& uid,
                       juce::String& error)
{
    const auto snapshot = engine.currentSnapshot();
    if (snapshot == nullptr
        || busIndex < 0
        || busIndex >= (int) snapshot->buses.size()
        || snapshot->buses[(size_t) busIndex] == nullptr)
    {
        error = "bus identity target not found";
        return false;
    }

    snapshot->buses[(size_t) busIndex]->uid =
        uid.isNotEmpty() ? uid : "bus-" + juce::String(busIndex);
    return true;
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
            if (! assignEffectIdentity(engine, "effect", trackIndex, i, spec, error))
                return false;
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
            if (! assignEffectIdentity(engine, "effect", trackIndex, i, spec, error))
                return false;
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
            if (! assignEffectIdentity(engine, "master_effect", -1, i, spec, error))
                return false;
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
            if (! assignEffectIdentity(engine, "master_effect", -1, i, spec, error))
                return false;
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
            if (! assignEffectIdentity(engine, "bus_effect", busIndex, i, spec, error))
                return false;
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
            if (! assignEffectIdentity(engine, "bus_effect", busIndex, i, spec, error))
                return false;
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
        if (! assignBusIdentity(engine, busIndex, spec.uid, error))
            return false;
        if (! addEffectsToBus(engine, busIndex, spec.effects, sampleRate, blockSize, error))
            return false;
    }
    return true;
}

struct PreloadedTrackAsset
{
    bool attempted = false;
    std::unique_ptr<juce::AudioBuffer<float>> audio;
    std::unique_ptr<tsov::SF2Synth> sf2;
    juce::String error;
    double loadMs = 0.0;
};

bool addMixSpecToEngine(tsov::MixEngine& engine,
                        const MixTrackSpec& spec,
                        double sampleRate,
                        int blockSize,
                        bool testPattern,
                        juce::String& error,
                        PreloadedTrackAsset* preloaded = nullptr)
{
    int trackIndex = -1;

    if (spec.type == "dormant")
    {
        trackIndex = engine.addDormantTrack(spec.name, (float) spec.gain, (float) spec.pan);
        if (trackIndex < 0)
        {
            error = "addDormantTrack failed";
            return false;
        }
    }
    else if (spec.type == "audio")
    {
        std::unique_ptr<juce::AudioBuffer<float>> audio;
        if (preloaded != nullptr && preloaded->attempted)
        {
            if (preloaded->error.isNotEmpty() || preloaded->audio == nullptr)
            {
                error = preloaded->error.isNotEmpty() ? preloaded->error : juce::String("preloaded audio asset missing");
                return false;
            }
            audio = std::move(preloaded->audio);
        }
        else
        {
            audio = loadAudioAsset(juce::File(spec.audio), error);
            if (audio == nullptr)
                return false;
        }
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
        std::unique_ptr<tsov::SF2Synth> synth;
        if (preloaded != nullptr && preloaded->attempted)
        {
            if (preloaded->error.isNotEmpty() || preloaded->sf2 == nullptr)
            {
                error = preloaded->error.isNotEmpty() ? preloaded->error : juce::String("preloaded sf2 synth missing");
                return false;
            }
            synth = std::move(preloaded->sf2);
        }
        else
        {
            synth = std::make_unique<tsov::SF2Synth>();
            if (! synth->load(spec.soundfont, spec.bank, spec.program, sampleRate, {}, error))
                return false;
        }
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

    if (! assignTrackIdentity(engine, trackIndex, spec.uid, error))
        return false;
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
            // P120: live.py sends normalized [0.0, 1.0] CC curves; values > 1.0 keep
            // raw 7-bit integer compatibility for direct callers / selftest.
            const auto scaled = (rawValue >= 0.0 && rawValue <= 1.0)
                ? (rawValue * 127.0)
                : rawValue;
            message = juce::MidiMessage::controllerEvent(
                1, cc, juce::jlimit(0, 127, (int) std::llround(scaled)));
        }
        else if (kind == "bend")
        {
            // P120: live.py sends normalized [-1.0, 1.0] bend (-1/0/1 -> 0/8192/16383);
            // values > 1.0 keep raw 14-bit pitch-wheel compatibility.
            const auto scaled = (rawValue >= -1.0 && rawValue <= 1.0)
                ? ((rawValue + 1.0) * 8192.0)
                : rawValue;
            message = juce::MidiMessage::pitchWheel(
                1, juce::jlimit(0, 16383, (int) std::llround(scaled)));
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

bool parseEffectSpecValue(const juce::var& value,
                          const juce::File& base,
                          const juce::String& ownerUid,
                          int effectIndex,
                          const juce::String& context,
                          MixEffectSpec& out,
                          juce::String& error)
{
    auto* object = value.getDynamicObject();
    if (object == nullptr)
    {
        error = context + " must be an object";
        return false;
    }

    if (! readOptionalUid(*object, context, out.uid, error))
        return false;
    if (out.uid.isEmpty())
        out.uid = "slot-" + ownerUid + "-" + juce::String(effectIndex);
    if (! readOptionalGeneration(*object, context, out.generation, error))
        return false;

    out.type = object->getProperty("type").toString().toLowerCase();
    if (out.type.isEmpty())
        out.type = "vst3";
    if (out.type != "vst3" && out.type != "builtin")
    {
        error = context + " unsupported effect type: " + out.type;
        return false;
    }

    if (out.type == "builtin")
    {
        out.kind = object->getProperty("kind").toString().toLowerCase();
        if (! tsov::BuiltinEffect::isSupportedKind(out.kind))
        {
            error = context + " unsupported builtin kind: " + out.kind;
            return false;
        }
        out.plugin = out.kind;
    }
    else
    {
        const auto pluginValue = object->hasProperty("plugin")
                               ? object->getProperty("plugin")
                               : object->getProperty("plugin_path");
        out.plugin = resolveMixPath(base, pluginValue.toString(), false).getFullPathName();
        if (out.plugin.isEmpty())
        {
            error = context + " has no plugin";
            return false;
        }
        const auto stateValue = object->hasProperty("state")
                              ? object->getProperty("state")
                              : object->getProperty("state_path");
        out.state = resolveMixPath(base, stateValue.toString(), true).getFullPathName();
    }

    out.name = object->getProperty("name").toString();
    if (out.name.isEmpty())
        out.name = out.type == "builtin"
                 ? out.kind + "-" + juce::String(effectIndex + 1)
                 : "fx-" + juce::String(effectIndex + 1);
    out.bypass = object->hasProperty("bypass")
               ? (bool) object->getProperty("bypass")
               : false;
    if (object->hasProperty("params"))
    {
        out.params = object->getProperty("params");
        if (out.params.getDynamicObject() == nullptr)
        {
            error = context + ".params must be an object";
            return false;
        }
    }
    return true;
}

bool parseTrackSpecValue(const juce::var& value,
                         const juce::File& base,
                         const juce::String& defaultUid,
                         const juce::String& context,
                         MixTrackSpec& out,
                         juce::String& error)
{
    auto* object = value.getDynamicObject();
    if (object == nullptr)
    {
        error = context + " must be an object";
        return false;
    }

    if (! readOptionalUid(*object, context, out.uid, error))
        return false;
    if (out.uid.isEmpty())
        out.uid = defaultUid;
    out.type = object->getProperty("type").toString().toLowerCase();
    if (out.type.isEmpty())
        out.type = "vst3";
    if (out.type == "sf2")
    {
        out.soundfont = resolveMixPath(base,
                                       object->getProperty("soundfont").toString(),
                                       true).getFullPathName();
        if (out.soundfont.isEmpty())
        {
            error = context + " has no soundfont";
            return false;
        }
        out.bank = object->hasProperty("bank")
                 ? (int) object->getProperty("bank")
                 : 0;
        out.program = object->hasProperty("program")
                    ? (int) object->getProperty("program")
                    : 0;
    }
    else if (out.type == "audio")
    {
        const auto pathValue = object->hasProperty("path")
                             ? object->getProperty("path")
                             : object->getProperty("audio");
        out.audio = resolveMixPath(base, pathValue.toString(), true).getFullPathName();
        if (out.audio.isEmpty())
        {
            error = context + " has no audio path";
            return false;
        }
    }
    else if (out.type == "dormant")
    {
        // Zero-cost placeholder track awakened later via replace_track_source.
    }
    else if (out.type == "vst3")
    {
        const auto pluginValue = object->hasProperty("plugin")
                               ? object->getProperty("plugin")
                               : object->getProperty("plugin_path");
        out.plugin = resolveMixPath(base, pluginValue.toString(), false).getFullPathName();
        if (out.plugin.isEmpty())
        {
            error = context + " has no plugin";
            return false;
        }
        const auto stateValue = object->hasProperty("state")
                              ? object->getProperty("state")
                              : object->getProperty("state_path");
        out.state = resolveMixPath(base, stateValue.toString(), true).getFullPathName();
    }
    else
    {
        error = context + " unsupported track type: " + out.type;
        return false;
    }

    out.name = object->getProperty("name").toString();
    if (out.name.isEmpty())
        out.name = "track";
    const auto readNumber = [object, &context, &error](const juce::String& key,
                                                       double& destination) -> bool
    {
        if (! object->hasProperty(key))
            return true;
        const auto numeric = object->getProperty(key);
        if (! varIsNumeric(numeric) || ! std::isfinite((double) numeric))
        {
            error = context + "." + key + " must be numeric";
            return false;
        }
        destination = (double) numeric;
        return true;
    };
    if (! readNumber("gain", out.gain)
        || ! readNumber("pan", out.pan))
        return false;
    if (object->hasProperty("bus"))
        out.bus = object->getProperty("bus").toString();
    if (object->hasProperty("note"))
        out.note = juce::jlimit(0, 127, (int) object->getProperty("note"));
    out.gain = juce::jlimit(0.0, 2.0, out.gain);
    out.pan = juce::jlimit(-1.0, 1.0, out.pan);
    if (object->hasProperty("params"))
    {
        out.params = object->getProperty("params");
        if (out.params.getDynamicObject() == nullptr)
        {
            error = context + ".params must be an object";
            return false;
        }
    }

    if (object->hasProperty("effects"))
    {
        auto* effects = object->getProperty("effects").getArray();
        if (effects == nullptr)
        {
            error = context + ".effects must be an array";
            return false;
        }
        for (int i = 0; i < effects->size(); ++i)
        {
            MixEffectSpec effect;
            if (! parseEffectSpecValue((*effects)[i],
                                       base,
                                       out.uid,
                                       i,
                                       context + ".effects[" + juce::String(i) + "]",
                                       effect,
                                       error))
                return false;
            out.effects.push_back(std::move(effect));
        }
    }
    return true;
}

bool buildStagedTrackSource(const MixTrackSpec& spec,
                            double sampleRate,
                            int blockSize,
                            bool testPattern,
                            tsov::MixEngine::StagedTrackSource& out,
                            juce::String& error)
{
    out.uid = spec.uid;
    out.name = spec.name;
    out.generation = juce::jmax<uint64_t>(1, spec.generation);
    out.noteOffset = spec.note - 60;
    out.gain = (float) spec.gain;
    out.pan = (float) spec.pan;
    out.testPattern = testPattern;

    if (spec.type == "dormant")
    {
        out.dormant = true;
        return true;
    }
    if (spec.type == "audio")
    {
        out.audio = loadAudioAsset(juce::File(spec.audio), error);
        return out.audio != nullptr;
    }
    if (spec.type == "sf2")
    {
        out.sf2 = std::make_unique<tsov::SF2Synth>();
        return out.sf2->load(spec.soundfont,
                             spec.bank,
                             spec.program,
                             sampleRate,
                             {},
                             error);
    }
    if (spec.type != "vst3")
    {
        error = "unsupported track type: " + spec.type;
        return false;
    }

    out.plugin = tsov::PluginHost::create(spec.plugin, sampleRate, blockSize, error);
    if (out.plugin == nullptr)
        return false;
    return applyStateAndParams(*out.plugin,
                               spec.state,
                               spec.params,
                               "staged track instrument " + spec.uid,
                               error);
}

std::shared_ptr<tsov::MixEngine::EffectSlot> buildStagedEffectSlot(
    const MixEffectSpec& spec,
    double sampleRate,
    int blockSize,
    const juce::String& context,
    juce::String& error)
{
    auto slot = std::make_shared<tsov::MixEngine::EffectSlot>();
    slot->uid = spec.uid;
    slot->name = spec.name;
    slot->pluginPath = spec.plugin;
    slot->instanceGeneration = juce::jmax<uint64_t>(1, spec.generation);
    slot->bypass.store(spec.bypass, std::memory_order_release);

    if (spec.type == "builtin")
    {
        slot->builtin = createBuiltinEffectFromSpec(spec,
                                                    sampleRate,
                                                    blockSize,
                                                    context,
                                                    error);
        if (slot->builtin == nullptr)
            return {};
    }
    else
    {
        slot->plugin = createEffectFromSpec(spec,
                                            sampleRate,
                                            blockSize,
                                            context,
                                            error);
        if (slot->plugin == nullptr)
            return {};
    }
    return slot;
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
    // P120: verify normalized bend (-1/0/1 -> 0/8192/16383) and normalized CC11 (0.5 -> 64)
    auto addPerf = [&perfJson](double t, const char* k, double v)
    {
        auto* o = new juce::DynamicObject();
        o->setProperty("time", t);
        o->setProperty("kind", k);
        o->setProperty("value", v);
        perfJson.add(juce::var(o));
    };
    addPerf(0.6, "bend", -1.0);
    addPerf(0.7, "bend", 0.0);
    addPerf(0.8, "bend", 1.0);
    addPerf(0.9, "cc11", 0.5);
    std::vector<tsov::MixPerfEvent> parsedPerf;
    juce::String perfError;
    if (! parsePerfEvents(juce::var(perfJson), parsedPerf, 48000.0, perfError)
        || parsedPerf.size() != 6
        || parsedPerf[0].sample != 12000
        || ! parsedPerf[0].message.isControllerOfType(11)
        || parsedPerf[0].message.getControllerValue() != 96
        || parsedPerf[1].sample != 24000
        || ! parsedPerf[1].message.isPitchWheel()
        || parsedPerf[1].message.getPitchWheelValue() != 12000
        || ! parsedPerf[2].message.isPitchWheel()
        || parsedPerf[2].message.getPitchWheelValue() != 0
        || ! parsedPerf[3].message.isPitchWheel()
        || parsedPerf[3].message.getPitchWheelValue() != 8192
        || ! parsedPerf[4].message.isPitchWheel()
        || parsedPerf[4].message.getPitchWheelValue() != 16383
        || ! parsedPerf[5].message.isControllerOfType(11)
        || parsedPerf[5].message.getControllerValue() != 64)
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

    juce::String parallelBounceError;
    if (! tsov::MixEngine::runParallelRenderAndOfflineBounceSelfTest(
            parallelBounceError))
    {
        line("parallel_render_offline_bounce=failed: " + parallelBounceError);
        return 1;
    }
    line("parallel_render_offline_bounce=ok");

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
    ScopedPluginCacheCleanup pluginCacheCleanup;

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
    ScopedPluginCacheCleanup pluginCacheCleanup;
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
    ScopedPluginCacheCleanup pluginCacheCleanup;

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
    ScopedPluginCacheCleanup pluginCacheCleanup;

    tsov::MixEngine engine;
    tsov::MixEngine::Config config;
    config.deviceSubstring = deviceSubstring;
    config.deviceTypeSubstring = deviceTypeSubstring;
    config.sampleRate = sampleRate;
    config.blockSize = blockSize;
    config.inputChannels = (monitorInput || recordPath.isNotEmpty()) ? 2 : 0;
    config.monitorInput = monitorInput;
    engine.configure(config);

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
        // P129: raise live manifest track limit from 16 to 128 for large arrangements.
        constexpr size_t kMaxManifestTracks = 128;
        if (specs.size() > kMaxManifestTracks)
        {
            std::cerr << "manifest has too many tracks (max 128)" << std::endl;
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
        juce::String windowUid;
        juce::String ownerUid;
        juce::String slotUid;
        uint64_t instanceGeneration = 1;
        int windowCount = 0;
    };

    struct CloseTarget
    {
        enum class Kind
        {
            trackSource,
            trackAll,
            effect,
            busAll
        };

        Kind kind = Kind::effect;
        juce::String ownerUid;
        juce::String slotUid;
        juce::String reason { "removed" };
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

        juce::String pinError;
        auto windowPin = engine.pinPlugin(normalisedTarget,
                                          trackIndex,
                                          fxIndex,
                                          pinError,
                                          false,
                                          200);
        if (windowPin == nullptr || ! windowPin->isValid())
        {
            result.error = pinError.isNotEmpty() ? pinError : "plugin not found";
            return result;
        }

        auto* plugin = windowPin->getPlugin();
        if (plugin == nullptr)
        {
            result.error = "plugin has no VST3 editor";
            return result;
        }

        juce::String ownerUid;
        juce::String slotUid;
        uint64_t instanceGeneration = 1;
        juce::String pluginName;
        juce::String pluginPath = plugin->getPluginDescription().fileOrIdentifier;
        if (normalisedTarget == "track")
        {
            auto* track = windowPin->getTrack();
            if (track == nullptr)
            {
                result.error = "track source not found";
                return result;
            }
            ownerUid = track->uid;
            slotUid = track->uid;
            instanceGeneration = track->sourceGeneration;
            pluginName = track->name;
        }
        else
        {
            auto* slot = windowPin->getEffectSlot();
            if (slot == nullptr)
            {
                result.error = "effect slot not found";
                return result;
            }
            ownerUid = ownerUidForEffect(normalisedTarget, trackIndex, fxIndex, slot);
            if (ownerUid.isEmpty())
            {
                result.error = "effect owner not found";
                return result;
            }
            slotUid = slot->uid;
            instanceGeneration = slot->instanceGeneration;
            pluginName = slot->name;
            pluginPath = slot->pluginPath;
        }
        if (pluginName.isEmpty())
            pluginName = plugin->getName();

        const EditorKey key { normalisedTarget, trackIndex, fxIndex };
        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            for (auto& entry : windows)
            {
                if (! (entry.key == key
                       || (entry.slotUid == slotUid
                           && entry.instanceGeneration == instanceGeneration)))
                    continue;

                if (statePath.isNotEmpty())
                    entry.statePath = statePath;
                entry.key = key;
                result.ok = true;
                result.alreadyOpen = true;
                result.plugin = entry.pluginName;
                result.statePath = entry.statePath;
                result.windowUid = entry.windowUid;
                result.ownerUid = entry.ownerUid;
                result.slotUid = entry.slotUid;
                result.instanceGeneration = entry.instanceGeneration;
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
            "tsov-host - " + pluginName,
            juce::Colours::darkgrey);
        const auto windowUid =
            "win-" + juce::String(nextWindowSequence.fetch_add(1));
        window->setUsingNativeTitleBar(true);
        window->setContentOwned(editor, true);
        window->setResizable(true, false);
        window->centreWithSize(juce::jmax(480, editor->getWidth()),
                               juce::jmax(320, editor->getHeight()));
        window->onClose = [this, windowUid]
        {
            juce::MessageManager::callAsync([this, windowUid]
            {
                juce::String closeError;
                closeEntry(windowUid, "user", true, &closeError);
            });
        };
        window->setVisible(true);
        window->toFront(true);

        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            Entry entry;
            entry.windowUid = windowUid;
            entry.ownerUid = ownerUid;
            entry.slotUid = slotUid;
            entry.instanceGeneration = instanceGeneration;
            entry.key = key;
            entry.pluginName = pluginName;
            entry.pluginPath = pluginPath;
            entry.statePath = statePath;
            entry.window = std::move(window);
            entry.windowPin = std::move(windowPin);
            windows.push_back(std::move(entry));
            result.windowCount = (int) windows.size();
        }

        result.ok = true;
        result.plugin = pluginName;
        result.statePath = statePath;
        result.windowUid = windowUid;
        result.ownerUid = ownerUid;
        result.slotUid = slotUid;
        result.instanceGeneration = instanceGeneration;
        return result;
    }

    int close(const juce::String& target, int trackIndex, int fxIndex, bool all)
    {
        return closeMatching([&](const Entry& entry)
        {
            return all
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
        }, "user", true).size();
    }

    int closeAll()
    {
        return close({}, -1, -1, true);
    }

    juce::Array<juce::var> closeForGraphPatch(const std::vector<CloseTarget>& targets)
    {
        std::map<juce::String, juce::String> matches;
        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            for (const auto& entry : windows)
            {
                for (const auto& target : targets)
                {
                    bool matched = false;
                    switch (target.kind)
                    {
                        case CloseTarget::Kind::trackSource:
                            matched = entry.key.target == "track"
                                   && entry.ownerUid == target.ownerUid;
                            break;
                        case CloseTarget::Kind::trackAll:
                            matched = (entry.key.target == "track"
                                       || entry.key.target == "effect")
                                   && entry.ownerUid == target.ownerUid;
                            break;
                        case CloseTarget::Kind::effect:
                            matched = entry.slotUid == target.slotUid
                                   && (target.ownerUid.isEmpty()
                                       || entry.ownerUid == target.ownerUid);
                            break;
                        case CloseTarget::Kind::busAll:
                            matched = entry.key.target == "bus_effect"
                                   && entry.ownerUid == target.ownerUid;
                            break;
                    }
                    if (matched)
                    {
                        matches[entry.windowUid] = target.reason;
                        break;
                    }
                }
            }
        }

        juce::Array<juce::var> closed;
        for (const auto& match : matches)
        {
            juce::String closeError;
            const auto record = closeEntry(match.first,
                                           match.second,
                                           true,
                                           &closeError);
            if (! record.isVoid())
                closed.add(record);
            else if (closeError.isNotEmpty())
                std::cerr << "editor close failed: " << closeError << std::endl;
        }
        return closed;
    }

    juce::Array<juce::var> updateWindowLocations()
    {
        jassert(juce::MessageManager::getInstance()->isThisTheMessageThread());

        const auto snapshot = engine.currentSnapshot();
        juce::Array<juce::var> updates;
        if (snapshot == nullptr)
            return updates;

        const juce::CriticalSection::ScopedLockType lock(windowsLock);
        for (auto& entry : windows)
        {
            int track = -1;
            int fxIndex = -1;
            if (! findDisplayLocation(*snapshot, entry, track, fxIndex))
                continue;
            if (entry.key.track == track && entry.key.fxIndex == fxIndex)
                continue;

            entry.key.track = track;
            entry.key.fxIndex = fxIndex;
            auto* update = new juce::DynamicObject();
            update->setProperty("window_uid", entry.windowUid);
            update->setProperty("owner_uid", entry.ownerUid);
            update->setProperty("slot_uid", entry.slotUid);
            update->setProperty("instance_generation",
                                (juce::int64) entry.instanceGeneration);
            update->setProperty("target", entry.key.target);
            update->setProperty("track", entry.key.track);
            update->setProperty("fx_index", entry.key.fxIndex);
            updates.add(juce::var(update));
        }
        return updates;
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
            window->setProperty("window_uid", entry.windowUid);
            window->setProperty("owner_uid", entry.ownerUid);
            window->setProperty("slot_uid", entry.slotUid);
            window->setProperty("instance_generation",
                                (juce::int64) entry.instanceGeneration);
            window->setProperty("target", entry.key.target);
            window->setProperty("track", entry.key.track);
            window->setProperty("fx_index", entry.key.fxIndex);
            window->setProperty("plugin", entry.pluginName);
            window->setProperty("state_path", entry.statePath);
            windowArray.add(juce::var(window));
        }
        result->setProperty("windows", windowArray);

        juce::Array<juce::var> closedArray;
        for (const auto& closed : recentClosed)
            closedArray.add(closed);
        result->setProperty("recent_closed", closedArray);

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
        juce::String windowUid;
        juce::String ownerUid;
        juce::String slotUid;
        uint64_t instanceGeneration = 1;
        EditorKey key;
        juce::String pluginName;
        juce::String pluginPath;
        juce::String statePath;
        std::unique_ptr<PluginEditorWindow> window;
        std::shared_ptr<tsov::MixEngine::PluginPinGuard> windowPin;
    };

    juce::String ownerUidForEffect(const juce::String& target,
                                   int ownerIndex,
                                   int fxIndex,
                                   const tsov::MixEngine::EffectSlot* slot) const
    {
        if (target == "master_effect")
            return "master";

        const auto snapshot = engine.currentSnapshot();
        if (snapshot == nullptr)
            return {};
        if (target == "effect")
        {
            if (ownerIndex < 0 || ownerIndex >= (int) snapshot->tracks.size())
                return {};
            const auto& effects = snapshot->tracks[(size_t) ownerIndex]->effects;
            if (fxIndex >= 0
                && fxIndex < (int) effects.size()
                && effects[(size_t) fxIndex].get() == slot)
                return snapshot->tracks[(size_t) ownerIndex]->uid;
        }
        else if (target == "bus_effect")
        {
            if (ownerIndex < 0 || ownerIndex >= (int) snapshot->buses.size())
                return {};
            const auto& effects = snapshot->buses[(size_t) ownerIndex]->effects;
            if (fxIndex >= 0
                && fxIndex < (int) effects.size()
                && effects[(size_t) fxIndex].get() == slot)
                return snapshot->buses[(size_t) ownerIndex]->uid;
        }
        return {};
    }

    bool findDisplayLocation(const tsov::MixEngine::GraphSnapshot& snapshot,
                             const Entry& entry,
                             int& track,
                             int& fxIndex) const
    {
        if (entry.key.target == "track")
        {
            for (int i = 0; i < (int) snapshot.tracks.size(); ++i)
                if (snapshot.tracks[(size_t) i] != nullptr
                    && snapshot.tracks[(size_t) i]->uid == entry.ownerUid)
                {
                    track = i;
                    fxIndex = 0;
                    return true;
                }
            return false;
        }

        if (entry.key.target == "effect")
        {
            for (int i = 0; i < (int) snapshot.tracks.size(); ++i)
            {
                const auto& owner = snapshot.tracks[(size_t) i];
                if (owner == nullptr || owner->uid != entry.ownerUid)
                    continue;
                for (int j = 0; j < (int) owner->effects.size(); ++j)
                {
                    const auto& effect = owner->effects[(size_t) j];
                    if (effect != nullptr
                        && effect->uid == entry.slotUid
                        && effect->instanceGeneration == entry.instanceGeneration)
                    {
                        track = i;
                        fxIndex = j;
                        return true;
                    }
                }
            }
            return false;
        }

        if (entry.key.target == "bus_effect")
        {
            for (int i = 0; i < (int) snapshot.buses.size(); ++i)
            {
                const auto& owner = snapshot.buses[(size_t) i];
                if (owner == nullptr || owner->uid != entry.ownerUid)
                    continue;
                for (int j = 0; j < (int) owner->effects.size(); ++j)
                {
                    const auto& effect = owner->effects[(size_t) j];
                    if (effect != nullptr
                        && effect->uid == entry.slotUid
                        && effect->instanceGeneration == entry.instanceGeneration)
                    {
                        track = i;
                        fxIndex = j;
                        return true;
                    }
                }
            }
            return false;
        }

        if (entry.key.target == "master_effect")
        {
            for (int i = 0; i < (int) snapshot.masterEffects.size(); ++i)
            {
                const auto& effect = snapshot.masterEffects[(size_t) i];
                if (effect != nullptr
                    && effect->uid == entry.slotUid
                    && effect->instanceGeneration == entry.instanceGeneration)
                {
                    track = -1;
                    fxIndex = i;
                    return true;
                }
            }
        }
        return false;
    }

    template <typename Match>
    juce::Array<juce::var> closeMatching(Match&& matches,
                                         const juce::String& reason,
                                         bool saveBeforeClose)
    {
        std::vector<juce::String> windowUids;
        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            for (const auto& entry : windows)
                if (matches(entry))
                    windowUids.push_back(entry.windowUid);
        }

        juce::Array<juce::var> closed;
        for (const auto& windowUid : windowUids)
        {
            juce::String closeError;
            auto record = closeEntry(windowUid,
                                     reason,
                                     saveBeforeClose,
                                     &closeError);
            if (! record.isVoid())
                closed.add(record);
            else if (closeError.isNotEmpty())
                std::cerr << "editor close failed: " << closeError << std::endl;
        }
        return closed;
    }

    juce::var closeEntry(const juce::String& windowUid,
                         const juce::String& reason,
                         bool saveBeforeClose,
                         juce::String* outError)
    {
        jassert(juce::MessageManager::getInstance()->isThisTheMessageThread());

        Entry entry;
        bool found = false;
        juce::int64 recordEpoch = 0;
        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            auto it = std::find_if(windows.begin(), windows.end(), [&windowUid](const Entry& candidate)
            {
                return candidate.windowUid == windowUid;
            });
            if (it != windows.end())
            {
                entry = std::move(*it);
                windows.erase(it);
                if (reason == "user")
                    ++closedEpoch;
                recordEpoch = closedEpoch;
                found = true;
            }
        }

        if (! found)
        {
            if (outError != nullptr)
                *outError = "editor window not found";
            return {};
        }

        bool savedOk = true;
        bool attemptedSave = false;
        if (saveBeforeClose && entry.statePath.isNotEmpty())
        {
            juce::String pinError;
            auto pin = engine.pinPlugin(entry.key.target,
                                        entry.key.track,
                                        entry.key.fxIndex,
                                        pinError,
                                        true,
                                        200);
            auto* plugin = pin != nullptr ? pin->getPlugin() : nullptr;
            if (plugin != nullptr)
            {
                attemptedSave = true;
                juce::String saveError;
                savedOk = tsov::PluginHost::saveState(*plugin, juce::File(entry.statePath), saveError);
                if (! savedOk)
                    std::cerr << "editor state save failed: " << saveError << std::endl;
            }
            else
            {
                // Builtin/SF2/audio sources have no VST3 state to persist.
                savedOk = entry.key.target != "track"
                       && entry.key.target != "effect"
                       && entry.key.target != "bus_effect"
                       && entry.key.target != "master_effect";
                if (! pinError.isEmpty())
                    std::cerr << "editor state pin failed: " << pinError << std::endl;
            }
        }

        auto* record = new juce::DynamicObject();
        record->setProperty("window_uid", entry.windowUid);
        record->setProperty("owner_uid", entry.ownerUid);
        record->setProperty("slot_uid", entry.slotUid);
        record->setProperty("instance_generation",
                            (juce::int64) entry.instanceGeneration);
        record->setProperty("target", entry.key.target);
        record->setProperty("track", entry.key.track);
        record->setProperty("fx_index", entry.key.fxIndex);
        record->setProperty("reason", reason);
        record->setProperty("plugin", entry.pluginName);
        record->setProperty("state_path", entry.statePath);
        record->setProperty("epoch", (juce::int64) recordEpoch);
        record->setProperty("save_attempted", attemptedSave);
        record->setProperty("saved_ok", savedOk);
        const auto recordVar = juce::var(record);

        {
            const juce::CriticalSection::ScopedLockType lock(windowsLock);
            if (reason == "user")
            {
                lastSavedPlugin = entry.pluginName;
                lastSavedStatePath = entry.statePath;
                lastSavedOk = savedOk;
            }
            recentClosed.push_back(recordVar);
            while (recentClosed.size() > 64)
                recentClosed.pop_front();
        }

        if (entry.window != nullptr)
        {
            entry.window->setVisible(false);
            entry.window->clearContentComponent();
            entry.window.reset();
        }
        entry.windowPin.reset();
        return recordVar;
    }

    tsov::MixEngine& engine;
    mutable juce::CriticalSection windowsLock;
    std::vector<Entry> windows;
    std::deque<juce::var> recentClosed;
    std::atomic<int> nextWindowSequence { 0 };
    juce::int64 closedEpoch = 0;
    juce::String lastSavedPlugin;
    juce::String lastSavedStatePath;
    bool lastSavedOk = false;
};

void syncTrackEditorOpenState(tsov::MixEngine& engine, const juce::var& status)
{
    const auto trackCount = engine.trackCount();
    std::vector<uint8_t> openTracks((size_t) juce::jmax(0, trackCount), 0);
    auto* statusObject = status.getDynamicObject();
    const auto windowsValue = statusObject != nullptr
        ? statusObject->getProperty("windows")
        : juce::var();
    auto* windows = windowsValue.getArray();
    if (windows != nullptr)
    {
        for (const auto& window : *windows)
        {
            const auto target =
                window.getProperty("target", {}).toString().toLowerCase();
            if (target != "track" && target != "instrument")
                continue;
            const auto trackIndex = (int) window.getProperty("track", -1);
            if (trackIndex >= 0
                && trackIndex < (int) openTracks.size())
                openTracks[(size_t) trackIndex] = 1;
        }
    }

    for (int i = 0; i < trackCount; ++i)
        engine.setTrackEditorOpen(
            i,
            i < (int) openTracks.size() && openTracks[(size_t) i] != 0);
}

struct MessageThreadCall
{
    std::atomic<double> startedMs { 0.0 };
    std::function<void()> function;
    juce::WaitableEvent done;
    juce::String error;
    std::atomic<bool> cancelled { false };
};

thread_local std::atomic<bool>* activeMessageThreadCancellation = nullptr;
std::atomic<const char*> activeMessageThreadOp { "" };

bool messageThreadCallCancelled()
{
    return activeMessageThreadCancellation != nullptr
        && activeMessageThreadCancellation->load(std::memory_order_acquire);
}

bool runOnMessageThread(std::function<void()> function,
                        juce::String& error,
                        int timeoutMs = 15000,
                        const char* opName = nullptr)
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
    const auto queuedMs = juce::Time::getMillisecondCounterHiRes();
    call->function = std::move(function);
    if (! juce::MessageManager::callAsync([call, opName]
        {
            if (call->cancelled.load(std::memory_order_acquire))
            {
                call->done.signal();
                return;
            }
            call->startedMs.store(juce::Time::getMillisecondCounterHiRes());
            auto* previousCancellation = activeMessageThreadCancellation;
            activeMessageThreadCancellation = &call->cancelled;
            const char* previousOp = activeMessageThreadOp.exchange(
                opName != nullptr ? opName : "message_thread_op",
                std::memory_order_acq_rel);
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
            activeMessageThreadOp.store(previousOp, std::memory_order_release);
            activeMessageThreadCancellation = previousCancellation;

            call->done.signal();
        }))
    {
        error = "could not post work to the message thread";
        return false;
    }

    if (! call->done.wait(juce::jmax(0, timeoutMs)))
    {
        call->cancelled.store(true, std::memory_order_release);
        const char* busy = activeMessageThreadOp.load(std::memory_order_acquire);
        error = (busy != nullptr && busy[0] != '\0')
            ? juce::String("message thread timeout (busy: ") + busy + ")"
            : juce::String("message thread timeout");
        const auto started = call->startedMs.load();
        const auto now = juce::Time::getMillisecondCounterHiRes();
        std::cerr << "[tsov-host] " << error << " op="
                  << (opName != nullptr ? opName : "unknown")
                  << " phase=" << (started > 0 ? "executing" : "queued")
                  << " queue_ms=" << (started > 0 ? started : now) - queuedMs
                  << " execution_ms=" << (started > 0 ? now - started : 0.0)
                  << " timeout_ms=" << timeoutMs << std::endl;
        return false;
    }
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
    ScopedPluginCacheCleanup pluginCacheCleanup;

    const auto startupStartTicks = juce::Time::getHighResolutionTicks();
    StartupTimingReport startupTiming;

    tsov::MixEngine engine;
    tsov::MixEngine::Config config;
    config.deviceSubstring = deviceSubstring;
    config.deviceTypeSubstring = deviceTypeSubstring;
    config.sampleRate = sampleRate;
    config.blockSize = blockSize;
    config.inputChannels = juce::jlimit(0, 2, inputChannels);
    config.monitorInput = monitorInput;
    engine.configure(config);

    std::vector<MixTrackSpec> specs;
    std::vector<MixBusSpec> busSpecs;
    std::vector<MixEffectSpec> masterEffectSpecs;
    juce::String manifestError;
    const auto manifestStartTicks = juce::Time::getHighResolutionTicks();
    if (! loadMixManifest(juce::File(manifestPath), specs, busSpecs,
                          masterEffectSpecs, manifestError, true))
    {
        std::cerr << "manifest load failed: " << manifestError << std::endl;
        return 6;
    }
    startupTiming.manifestMs = ticksToMs(manifestStartTicks, juce::Time::getHighResolutionTicks());
    // P129: raise live manifest track limit from 16 to 128 for large arrangements.
    constexpr size_t kMaxManifestTracks = 128;
    if (specs.size() > kMaxManifestTracks)
    {
        std::cerr << "manifest track count invalid (max 128)" << std::endl;
        return 6;
    }

    {
        const auto busesStartTicks = juce::Time::getHighResolutionTicks();
        juce::String busLoadError;
        if (! addBusSpecsToEngine(engine, busSpecs, sampleRate, blockSize, busLoadError))
        {
            std::cerr << "bus load failed: " << busLoadError << std::endl;
            return 4;
        }
        startupTiming.busesMs = ticksToMs(busesStartTicks, juce::Time::getHighResolutionTicks());
    }

    {
        const auto tracksStartTicks = juce::Time::getHighResolutionTicks();
        std::vector<PreloadedTrackAsset> preloaded(specs.size());
        std::vector<size_t> preloadIndices;
        preloadIndices.reserve(specs.size());
        for (size_t i = 0; i < specs.size(); ++i)
        {
            if (specs[i].type == "audio" || specs[i].type == "sf2")
                preloadIndices.push_back(i);
        }
        if (preloadIndices.size() >= 2)
        {
            const auto workerCount = juce::jmin<size_t>(4, preloadIndices.size());
            std::atomic<size_t> cursor { 0 };
            std::vector<std::thread> workers;
            workers.reserve(workerCount);
            for (size_t w = 0; w < workerCount; ++w)
            {
                workers.emplace_back([&]()
                {
                    while (true)
                    {
                        const auto pos = cursor.fetch_add(1, std::memory_order_relaxed);
                        if (pos >= preloadIndices.size())
                            break;
                        const auto idx = preloadIndices[pos];
                        const auto& spec = specs[idx];
                        auto& slot = preloaded[idx];
                        slot.attempted = true;
                        const auto t0 = juce::Time::getHighResolutionTicks();
                        if (spec.type == "audio")
                        {
                            slot.audio = loadAudioAsset(juce::File(spec.audio), slot.error);
                        }
                        else if (spec.type == "sf2")
                        {
                            slot.sf2 = std::make_unique<tsov::SF2Synth>();
                            if (! slot.sf2->load(spec.soundfont,
                                                 spec.bank,
                                                 spec.program,
                                                 sampleRate,
                                                 {},
                                                 slot.error))
                            {
                                slot.sf2.reset();
                            }
                        }
                        slot.loadMs = ticksToMs(t0, juce::Time::getHighResolutionTicks());
                    }
                });
            }
            for (auto& worker : workers)
                worker.join();
        }

        startupTiming.tracks.reserve(specs.size());
        for (size_t i = 0; i < specs.size(); ++i)
        {
            const auto& spec = specs[i];
            const auto trackStartTicks = juce::Time::getHighResolutionTicks();
            juce::String loadError;
            if (! addMixSpecToEngine(engine,
                                     spec,
                                     sampleRate,
                                     blockSize,
                                     false,
                                     loadError,
                                     preloaded[i].attempted ? &preloaded[i] : nullptr))
            {
                std::cerr << "track load failed: " << loadError << std::endl;
                return 4;
            }
            StartupTrackTiming item;
            item.index = (int) i;
            item.name = spec.name;
            item.type = spec.type;
            item.ms = preloaded[i].loadMs
                    + ticksToMs(trackStartTicks, juce::Time::getHighResolutionTicks());
            startupTiming.tracks.push_back(std::move(item));
        }
        startupTiming.tracksMs = ticksToMs(tracksStartTicks, juce::Time::getHighResolutionTicks());
    }
    {
        const auto masterStartTicks = juce::Time::getHighResolutionTicks();
        juce::String masterLoadError;
        if (! addMasterEffectsToEngine(engine, masterEffectSpecs, sampleRate, blockSize, masterLoadError))
        {
            std::cerr << "master effect load failed: " << masterLoadError << std::endl;
            return 4;
        }
        startupTiming.masterEffectsMs = ticksToMs(masterStartTicks, juce::Time::getHighResolutionTicks());
    }

    const auto openStartTicks = juce::Time::getHighResolutionTicks();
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
    startupTiming.openMs = ticksToMs(openStartTicks, juce::Time::getHighResolutionTicks());
    startupTiming.totalMs = ticksToMs(startupStartTicks, juce::Time::getHighResolutionTicks());

    {
        auto sorted = startupTiming.tracks;
        std::sort(sorted.begin(), sorted.end(), [](const StartupTrackTiming& a, const StartupTrackTiming& b)
        {
            return a.ms > b.ms;
        });
        juce::String topSummary;
        const auto topCount = juce::jmin<size_t>(5, sorted.size());
        for (size_t i = 0; i < topCount; ++i)
        {
            if (i > 0)
                topSummary << ", ";
            topSummary << sorted[i].name << "(" << sorted[i].type << "):"
                       << juce::String(sorted[i].ms, 1) << "ms";
        }
        std::cerr << "startup_timing total=" << juce::String(startupTiming.totalMs, 1)
                  << "ms manifest=" << juce::String(startupTiming.manifestMs, 1)
                  << "ms buses=" << juce::String(startupTiming.busesMs, 1)
                  << "ms tracks=" << juce::String(startupTiming.tracksMs, 1)
                  << "ms master=" << juce::String(startupTiming.masterEffectsMs, 1)
                  << "ms open=" << juce::String(startupTiming.openMs, 1)
                  << "ms top=[" << topSummary << "]"
                  << std::endl;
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

    auto applyGraph = [&engine, parseNotes, sampleRate](const juce::var& graphValue,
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

    auto applyOps = [&engine, parseNotes, sampleRate](const juce::var& opsValue,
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

    const auto manifestBase = manifestPath.isNotEmpty()
                            ? juce::File(manifestPath).getParentDirectory()
                            : juce::File::getCurrentWorkingDirectory();
    auto applyGraphPatch = [&engine,
                            &editorManager,
                            manifestBase,
                            sampleRate,
                            blockSize](const juce::var& params,
                                       std::atomic<int>& activeOp,
                                       juce::String& error,
                                       juce::var& resultValue) -> bool
    {
        auto* paramsObject = params.getDynamicObject();
        if (paramsObject == nullptr)
        {
            error = "graph_patch params must be an object";
            return false;
        }

        juce::int64 baseGraphRev = -1;
        if (paramsObject->hasProperty("base_graph_rev"))
        {
            const auto value = paramsObject->getProperty("base_graph_rev");
            if (! varIsNumeric(value)
                || ! std::isfinite((double) value)
                || std::floor((double) value) != (double) value)
            {
                error = "base_graph_rev must be an integer";
                return false;
            }
            baseGraphRev = (juce::int64) value;
        }
        if (baseGraphRev >= 0
            && (uint64_t) baseGraphRev != engine.graphRevision())
        {
            error = "graph revision conflict";
            return false;
        }

        auto* ops = paramsObject->getProperty("ops").getArray();
        if (ops == nullptr)
        {
            error = "graph_patch.ops must be an array";
            return false;
        }

        tsov::MixEngine::GraphTransaction transaction(engine);
        if (! transaction.cloneCurrentGraph(error))
            return false;

        const auto findTrackIndex = [&transaction](const juce::String& uid) -> int
        {
            const auto& tracks = transaction.getStagingGraph().tracks;
            for (int i = 0; i < (int) tracks.size(); ++i)
                if (tracks[(size_t) i] != nullptr && tracks[(size_t) i]->uid == uid)
                    return i;
            return -1;
        };
        const auto findBusIndex = [&transaction](const juce::String& uid) -> int
        {
            const auto& buses = transaction.getStagingGraph().buses;
            for (int i = 0; i < (int) buses.size(); ++i)
                if (buses[(size_t) i] != nullptr && buses[(size_t) i]->uid == uid)
                    return i;
            return -1;
        };
        const auto findBusIndexByName = [&transaction](const juce::String& name) -> int
        {
            const auto& buses = transaction.getStagingGraph().buses;
            for (int i = 0; i < (int) buses.size(); ++i)
                if (buses[(size_t) i] != nullptr && buses[(size_t) i]->name == name)
                    return i;
            return -1;
        };
        const auto effectList = [&transaction](const juce::String& target,
                                               int ownerIndex)
            -> std::vector<std::shared_ptr<tsov::MixEngine::EffectSlot>>*
        {
            auto& staged = transaction.getStagingGraph();
            if (target == "effect")
            {
                if (ownerIndex < 0 || ownerIndex >= (int) staged.tracks.size())
                    return nullptr;
                return &staged.tracks[(size_t) ownerIndex]->effects;
            }
            if (target == "bus_effect")
            {
                if (ownerIndex < 0 || ownerIndex >= (int) staged.buses.size())
                    return nullptr;
                return &staged.buses[(size_t) ownerIndex]->effects;
            }
            if (target == "master_effect")
                return &staged.masterEffects;
            return nullptr;
        };
        const auto findEffectIndex = [&effectList](const juce::String& target,
                                                   int ownerIndex,
                                                   const juce::String& slotUid) -> int
        {
            auto* effects = effectList(target, ownerIndex);
            if (effects == nullptr)
                return -1;
            for (int i = 0; i < (int) effects->size(); ++i)
                if ((*effects)[(size_t) i] != nullptr
                    && (*effects)[(size_t) i]->uid == slotUid)
                    return i;
            return -1;
        };
        const auto readGeneration = [](const juce::var& opValue,
                                       uint64_t fallback,
                                       juce::String& parseError) -> uint64_t
        {
            if (! opValue.hasProperty("instance_generation"))
                return fallback;
            const auto generationValue = opValue.getProperty("instance_generation", {});
            if (! varIsNumeric(generationValue)
                || ! std::isfinite((double) generationValue)
                || (double) generationValue < 1.0
                || (double) generationValue
                   > (double) std::numeric_limits<int64_t>::max()
                || std::floor((double) generationValue) != (double) generationValue)
            {
                parseError = "instance_generation must be a positive integer";
                return 0;
            }
            return (uint64_t) (double) generationValue;
        };

        std::vector<EditorManager::CloseTarget> closeTargets;
        std::vector<juce::String> appliedOpIds;
        std::map<juce::String, uint64_t> newGenerations;
        auto recordGeneration = [&newGenerations](const juce::String& uid,
                                                   uint64_t generation)
        {
            if (uid.isNotEmpty())
                newGenerations[uid] = juce::jmax<uint64_t>(1, generation);
        };

        for (int opIndex = 0; opIndex < ops->size(); ++opIndex)
        {
            activeOp.store(opIndex);
            if (messageThreadCallCancelled())
            {
                error = "message thread timeout";
                return false;
            }
            const auto opValue = (*ops)[opIndex];
            auto* op = opValue.getDynamicObject();
            if (op == nullptr)
            {
                error = "graph_patch.ops[" + juce::String(opIndex) + "] must be an object";
                return false;
            }
            const auto kind = opValue.getProperty("op", {}).toString().toLowerCase();
            const auto context = "graph_patch.ops[" + juce::String(opIndex) + "]";
            auto opId = opValue.getProperty("op_id", {}).toString();
            if (opId.isEmpty())
                opId = opValue.getProperty("id", {}).toString();
            if (opId.isEmpty())
                opId = "op-" + juce::String(opIndex);

            if (kind == "replace_track_source")
            {
                const auto trackUid = opValue.getProperty("track_uid", {}).toString();
                if (trackUid.isEmpty())
                {
                    error = context + " requires track_uid";
                    return false;
                }
                const auto currentIndex = findTrackIndex(trackUid);
                if (currentIndex < 0)
                {
                    error = "track uid not found: " + trackUid;
                    return false;
                }
                if (op->hasProperty("expected_index")
                    && (int) opValue.getProperty("expected_index", {}) != currentIndex)
                {
                    error = context + " expected_index does not match track uid (expected="
                          + opValue.getProperty("expected_index", {}).toString()
                          + ", actual=" + juce::String(currentIndex) + ")";
                    return false;
                }

                const auto sourceValue = op->hasProperty("source")
                                       ? opValue.getProperty("source", {})
                                       : (op->hasProperty("spec")
                                          ? opValue.getProperty("spec", {})
                                          : opValue);
                MixTrackSpec spec;
                if (! parseTrackSpecValue(sourceValue,
                                          manifestBase,
                                          trackUid,
                                          context + ".source",
                                          spec,
                                          error))
                    return false;
                spec.uid = trackUid;
                const auto requestedGeneration = readGeneration(opValue,
                                                                spec.generation,
                                                                error);
                if (requestedGeneration == 0)
                    return false;
                spec.generation = requestedGeneration;

                const auto activeRate = engine.sampleRate() > 0.0 ? engine.sampleRate() : sampleRate;
                const auto activeBlock = engine.blockSize() > 0 ? engine.blockSize() : blockSize;
                tsov::MixEngine::StagedTrackSource staged;
                if (! buildStagedTrackSource(spec,
                                             activeRate,
                                             activeBlock,
                                             false,
                                             staged,
                                             error))
                    return false;
                if (! transaction.replaceTrackSource(currentIndex,
                                                     std::move(staged),
                                                     error))
                    return false;

                EditorManager::CloseTarget closed;
                closed.kind = EditorManager::CloseTarget::Kind::trackSource;
                closed.ownerUid = trackUid;
                closed.reason = "replaced";
                closeTargets.push_back(std::move(closed));
            }
            else if (kind == "add_track")
            {
                const auto specValue = op->hasProperty("spec")
                                     ? opValue.getProperty("spec", {})
                                     : opValue;
                MixTrackSpec spec;
                const auto defaultUid = "trk-"
                                      + juce::String((int) transaction.getStagingGraph().tracks.size());
                if (! parseTrackSpecValue(specValue,
                                          manifestBase,
                                          defaultUid,
                                          context + ".spec",
                                          spec,
                                          error))
                    return false;
                const auto requestedUid = opValue.getProperty("track_uid", {}).toString();
                if (requestedUid.isNotEmpty())
                    spec.uid = requestedUid;

                const auto activeRate = engine.sampleRate() > 0.0 ? engine.sampleRate() : sampleRate;
                const auto activeBlock = engine.blockSize() > 0 ? engine.blockSize() : blockSize;
                tsov::MixEngine::StagedTrackSource staged;
                if (! buildStagedTrackSource(spec,
                                             activeRate,
                                             activeBlock,
                                             false,
                                             staged,
                                             error))
                    return false;
                const auto atIndex = op->hasProperty("at")
                                   ? (int) opValue.getProperty("at", {})
                                   : (int) transaction.getStagingGraph().tracks.size();
                int insertedIndex = -1;
                if (! transaction.insertTrack(atIndex,
                                              std::move(staged),
                                              insertedIndex,
                                              error))
                    return false;

                auto& inserted = transaction.getStagingGraph().tracks[(size_t) insertedIndex];
                inserted->busName = spec.bus;
                for (int effectIndex = 0;
                     effectIndex < (int) spec.effects.size();
                     ++effectIndex)
                {
                    const auto& effectSpec = spec.effects[(size_t) effectIndex];
                    auto slot = buildStagedEffectSlot(
                        effectSpec,
                        activeRate,
                        activeBlock,
                        context + ".spec.effects[" + juce::String(effectIndex) + "]",
                        error);
                    if (slot == nullptr)
                        return false;
                    if (! transaction.insertEffect("effect",
                                                   insertedIndex,
                                                   effectIndex,
                                                   slot,
                                                   error))
                        return false;
                    recordGeneration(effectSpec.uid, slot->instanceGeneration);
                }
            }
            else if (kind == "remove_track")
            {
                if (! op->hasProperty("track_uid") && ! op->hasProperty("expected_index"))
                {
                    error = context + " requires track_uid or expected_index";
                    return false;
                }
                const auto trackUid = opValue.getProperty("track_uid", {}).toString();
                const auto index = trackUid.isNotEmpty()
                                 ? findTrackIndex(trackUid)
                                 : (int) opValue.getProperty("expected_index", -1);
                if (index < 0
                    || index >= (int) transaction.getStagingGraph().tracks.size())
                {
                    error = context + " track not found";
                    return false;
                }
                if (op->hasProperty("expected_index")
                    && (int) opValue.getProperty("expected_index", {}) != index)
                {
                    error = context + " expected_index does not match track uid (expected="
                          + opValue.getProperty("expected_index", {}).toString()
                          + ", actual=" + juce::String(index) + ")";
                    return false;
                }
                const auto removedUid =
                    transaction.getStagingGraph().tracks[(size_t) index]->uid;
                if (! transaction.removeTrack(index, error))
                    return false;

                EditorManager::CloseTarget closed;
                closed.kind = EditorManager::CloseTarget::Kind::trackAll;
                closed.ownerUid = removedUid;
                closed.reason = "removed";
                closeTargets.push_back(std::move(closed));
            }
            else if (kind == "move_tracks" || kind == "move_track")
            {
                std::vector<int> order;
                if (op->hasProperty("order"))
                {
                    auto* orderArray = opValue.getProperty("order", {}).getArray();
                    if (orderArray == nullptr)
                    {
                        error = context + ".order must be an array";
                        return false;
                    }
                    for (const auto& item : *orderArray)
                    {
                        if (varIsNumeric(item))
                        {
                            order.push_back((int) item);
                        }
                        else
                        {
                            const auto index = findTrackIndex(item.toString());
                            if (index < 0)
                            {
                                error = context + ".order contains unknown track uid";
                                return false;
                            }
                            order.push_back(index);
                        }
                    }
                }
                else
                {
                    const auto trackUid = opValue.getProperty("track_uid", {}).toString();
                    const auto from = findTrackIndex(trackUid);
                    const auto to = (int) opValue.getProperty("to_index", -1);
                    if (from < 0
                        || to < 0
                        || to >= (int) transaction.getStagingGraph().tracks.size())
                    {
                        error = context + " requires a valid track_uid/to_index";
                        return false;
                    }
                    for (int i = 0;
                         i < (int) transaction.getStagingGraph().tracks.size();
                         ++i)
                        order.push_back(i);
                    const auto moved = order[(size_t) from];
                    order.erase(order.begin() + from);
                    order.insert(order.begin() + to, moved);
                }
                if (! transaction.moveTracks(order, error))
                    return false;
            }
            else if (kind == "insert_effect"
                     || kind == "replace_effect"
                     || kind == "replace_bus_effect"
                     || kind == "remove_effect"
                     || kind == "reorder_effects")
            {
                const auto ownerUid = opValue.getProperty("owner_uid", {}).toString();
                auto target = opValue.getProperty("target", {}).toString().toLowerCase();
                if (target == "track" || target == "track_effect")
                    target = "effect";
                else if (target == "bus")
                    target = "bus_effect";
                else if (target == "master")
                    target = "master_effect";
                if (target.isEmpty())
                {
                    if (ownerUid == "master")
                        target = "master_effect";
                    else if (findTrackIndex(ownerUid) >= 0)
                        target = "effect";
                    else if (findBusIndex(ownerUid) >= 0)
                        target = "bus_effect";
                }
                if (target != "effect"
                    && target != "bus_effect"
                    && target != "master_effect")
                {
                    error = context + " has unknown effect owner target";
                    return false;
                }

                int ownerIndex = -1;
                if (target == "effect")
                {
                    ownerIndex = findTrackIndex(ownerUid);
                    if (ownerIndex < 0)
                    {
                        error = context + " track owner not found: " + ownerUid;
                        return false;
                    }
                }
                else if (target == "bus_effect")
                {
                    ownerIndex = findBusIndex(ownerUid);
                    if (ownerIndex < 0)
                    {
                        error = context + " bus owner not found: " + ownerUid;
                        return false;
                    }
                }

                if (kind == "insert_effect")
                {
                    const auto slotUid = opValue.getProperty("slot_uid", {}).toString();
                    if (slotUid.isEmpty())
                    {
                        error = context + " requires slot_uid";
                        return false;
                    }
                    const auto effectValue = op->hasProperty("effect")
                                           ? opValue.getProperty("effect", {})
                                           : (op->hasProperty("spec")
                                              ? opValue.getProperty("spec", {})
                                              : opValue);
                    MixEffectSpec spec;
                    if (! parseEffectSpecValue(effectValue,
                                               manifestBase,
                                               ownerUid,
                                               0,
                                               context + ".effect",
                                               spec,
                                               error))
                        return false;
                    spec.uid = slotUid;
                    const auto generation = readGeneration(opValue,
                                                           spec.generation,
                                                           error);
                    if (generation == 0)
                        return false;
                    spec.generation = generation;

                    auto slot = buildStagedEffectSlot(spec,
                                                      sampleRate,
                                                      blockSize,
                                                      context + ".effect",
                                                      error);
                    if (slot == nullptr)
                        return false;
                    const auto atIndex = op->hasProperty("at")
                                       ? (int) opValue.getProperty("at", {})
                                       : (int) effectList(target, ownerIndex)->size();
                    if (! transaction.insertEffect(target,
                                                   ownerIndex,
                                                   atIndex,
                                                   slot,
                                                   error))
                        return false;
                    recordGeneration(spec.uid, slot->instanceGeneration);
                }
                else if (kind == "reorder_effects")
                {
                    auto* ordered = opValue.getProperty("ordered_slot_uids", {}).getArray();
                    if (ordered == nullptr)
                    {
                        error = context + " requires ordered_slot_uids";
                        return false;
                    }
                    std::vector<int> order;
                    order.reserve((size_t) ordered->size());
                    for (const auto& item : *ordered)
                    {
                        const auto index = findEffectIndex(target,
                                                           ownerIndex,
                                                           item.toString());
                        if (index < 0)
                        {
                            error = context + " ordered_slot_uids contains unknown slot";
                            return false;
                        }
                        order.push_back(index);
                    }
                    if (! transaction.reorderEffects(target,
                                                     ownerIndex,
                                                     order,
                                                     error))
                        return false;
                }
                else
                {
                    const auto slotUid = opValue.getProperty("slot_uid", {}).toString();
                    if (slotUid.isEmpty())
                    {
                        error = context + " requires slot_uid";
                        return false;
                    }
                    const auto fxIndex = findEffectIndex(target, ownerIndex, slotUid);
                    if (fxIndex < 0)
                    {
                        error = "effect slot uid not found: " + slotUid;
                        return false;
                    }
                    if (op->hasProperty("expected_index")
                        && (int) opValue.getProperty("expected_index", {}) != fxIndex)
                    {
                        error = context + " expected_index does not match slot uid";
                        return false;
                    }

                    if (kind == "replace_effect" || kind == "replace_bus_effect")
                    {
                        const auto effectValue = op->hasProperty("effect")
                                               ? opValue.getProperty("effect", {})
                                               : (op->hasProperty("spec")
                                                  ? opValue.getProperty("spec", {})
                                                  : opValue);
                        MixEffectSpec spec;
                        if (! parseEffectSpecValue(effectValue,
                                                   manifestBase,
                                                   ownerUid,
                                                   fxIndex,
                                                   context + ".effect",
                                                   spec,
                                                   error))
                            return false;
                        spec.uid = slotUid;
                        const auto generation = readGeneration(opValue,
                                                               spec.generation,
                                                               error);
                        if (generation == 0)
                            return false;
                        spec.generation = generation;
                        auto slot = buildStagedEffectSlot(spec,
                                                          sampleRate,
                                                          blockSize,
                                                          context + ".effect",
                                                          error);
                        if (slot == nullptr)
                            return false;
                        if (! transaction.replaceEffect(target,
                                                        ownerIndex,
                                                        fxIndex,
                                                        slot,
                                                        error))
                            return false;
                        recordGeneration(spec.uid, slot->instanceGeneration);
                    }
                    else if (kind == "remove_effect")
                    {
                        if (! transaction.removeEffect(target,
                                                       ownerIndex,
                                                       fxIndex,
                                                       error))
                            return false;
                    }
                    if (kind == "replace_effect"
                        || kind == "replace_bus_effect"
                        || kind == "remove_effect")
                    {
                        EditorManager::CloseTarget closed;
                        closed.kind = EditorManager::CloseTarget::Kind::effect;
                        closed.ownerUid = ownerUid;
                        closed.slotUid = slotUid;
                        closed.reason = kind == "remove_effect" ? "removed" : "replaced";
                        closeTargets.push_back(std::move(closed));
                    }
                }
            }
            else if (kind == "add_bus")
            {
                const auto busValue = op->hasProperty("spec")
                                    ? opValue.getProperty("spec", {})
                                    : opValue;
                auto* busObject = busValue.getDynamicObject();
                if (busObject == nullptr)
                {
                    error = context + ".spec must be an object";
                    return false;
                }
                const auto name = busValue.getProperty("name", {}).toString().trim();
                if (name.isEmpty())
                {
                    error = context + " requires name";
                    return false;
                }
                auto uid = busValue.getProperty("uid", {}).toString().trim();
                if (uid.isEmpty())
                    uid = busValue.getProperty("bus_uid", {}).toString().trim();
                if (uid.isEmpty())
                    uid = "bus-" + juce::String((int) transaction.getStagingGraph().buses.size());
                if (busObject->hasProperty("gain")
                    && (! varIsNumeric(busValue.getProperty("gain", {}))
                        || ! std::isfinite((double) busValue.getProperty("gain", {}))))
                {
                    error = context + ".gain must be finite numeric";
                    return false;
                }
                if (busObject->hasProperty("pan")
                    && (! varIsNumeric(busValue.getProperty("pan", {}))
                        || ! std::isfinite((double) busValue.getProperty("pan", {}))))
                {
                    error = context + ".pan must be finite numeric";
                    return false;
                }
                const auto gain = busObject->hasProperty("gain")
                                ? (float) (double) busValue.getProperty("gain", {})
                                : 1.0f;
                const auto pan = busObject->hasProperty("pan")
                               ? (float) (double) busValue.getProperty("pan", {})
                               : 0.0f;
                const auto mute = busObject->hasProperty("mute")
                                ? (bool) busValue.getProperty("mute", {})
                                : false;
                int busIndex = -1;
                if (! transaction.addBus(name,
                                         gain,
                                         pan,
                                         mute,
                                         busIndex,
                                         error,
                                         uid))
                    return false;
                if (busObject->hasProperty("effects"))
                {
                    auto* effects = busValue.getProperty("effects", {}).getArray();
                    if (effects == nullptr)
                    {
                        error = context + ".effects must be an array";
                        return false;
                    }
                    for (int i = 0; i < effects->size(); ++i)
                    {
                        MixEffectSpec effectSpec;
                        if (! parseEffectSpecValue(
                                (*effects)[i],
                                manifestBase,
                                uid,
                                i,
                                context + ".effects[" + juce::String(i) + "]",
                                effectSpec,
                                error))
                            return false;
                        auto slot = buildStagedEffectSlot(
                            effectSpec,
                            sampleRate,
                            blockSize,
                            context + ".effects[" + juce::String(i) + "]",
                            error);
                        if (slot == nullptr)
                            return false;
                        if (! transaction.insertEffect("bus_effect",
                                                       busIndex,
                                                       i,
                                                       slot,
                                                       error))
                            return false;
                        recordGeneration(effectSpec.uid, slot->instanceGeneration);
                    }
                }
            }
            else if (kind == "remove_bus")
            {
                auto busUid = opValue.getProperty("bus_uid", {}).toString().trim();
                if (busUid.isEmpty())
                    busUid = opValue.getProperty("uid", {}).toString().trim();
                auto busIndex = busUid.isNotEmpty()
                              ? findBusIndex(busUid)
                              : -1;
                if (busIndex < 0 && op->hasProperty("name"))
                    busIndex = findBusIndexByName(opValue.getProperty("name", {}).toString());
                if (busIndex < 0)
                {
                    error = context + " bus not found";
                    return false;
                }
                busUid = transaction.getStagingGraph().buses[(size_t) busIndex]->uid;
                if (! transaction.removeBus(busIndex, error))
                    return false;

                EditorManager::CloseTarget closed;
                closed.kind = EditorManager::CloseTarget::Kind::busAll;
                closed.ownerUid = busUid;
                closed.reason = "removed";
                closeTargets.push_back(std::move(closed));
            }
            else
            {
                error = "unsupported graph_patch op: " + kind;
                return false;
            }

            appliedOpIds.push_back(opId);
        }

        if (messageThreadCallCancelled())
        {
            error = "message thread timeout";
            return false;
        }

        {
            const auto& staged = transaction.getStagingGraph();
            std::vector<juce::String> ids;
            const auto checkUnique = [&ids, &error](const juce::String& uid,
                                                    const juce::String& context)
            {
                if (uid.isEmpty())
                {
                    error = context + " has an empty uid";
                    return false;
                }
                if (std::find(ids.begin(), ids.end(), uid) != ids.end())
                {
                    error = "duplicate graph uid: " + uid;
                    return false;
                }
                ids.push_back(uid);
                return true;
            };
            for (int i = 0; i < (int) staged.tracks.size(); ++i)
                if (staged.tracks[(size_t) i] == nullptr
                    || ! checkUnique(staged.tracks[(size_t) i]->uid,
                                     "staged track " + juce::String(i)))
                    return false;
            for (int i = 0; i < (int) staged.buses.size(); ++i)
                if (staged.buses[(size_t) i] == nullptr
                    || ! checkUnique(staged.buses[(size_t) i]->uid,
                                     "staged bus " + juce::String(i)))
                    return false;

            const auto checkEffects = [&checkUnique](
                const std::vector<std::shared_ptr<tsov::MixEngine::EffectSlot>>& effects,
                const juce::String& context)
            {
                for (int i = 0; i < (int) effects.size(); ++i)
                    if (effects[(size_t) i] == nullptr
                        || ! checkUnique(effects[(size_t) i]->uid,
                                         context + "[" + juce::String(i) + "]"))
                        return false;
                return true;
            };
            for (const auto& track : staged.tracks)
                if (! checkEffects(track->effects, "staged track effect"))
                    return false;
            for (const auto& bus : staged.buses)
                if (! checkEffects(bus->effects, "staged bus effect"))
                    return false;
            if (! checkEffects(staged.masterEffects, "staged master effect"))
                return false;
        }

        if (engine.graphRevision()
            != transaction.getStagingGraph().baseRevision)
        {
            error = "graph revision conflict";
            return false;
        }
        if (messageThreadCallCancelled())
        {
            error = "message thread timeout";
            return false;
        }

        activeOp.store(-2);
        const auto closedWindows = editorManager.closeForGraphPatch(closeTargets);
        uint64_t committedRevision = 0;
        std::vector<std::shared_ptr<tsov::MixEngine::Track>> retiredTracks;
        std::vector<std::shared_ptr<tsov::MixEngine::EffectSlot>> retiredEffects;
        std::vector<std::shared_ptr<tsov::MixEngine::Bus>> retiredBuses;
        if (! transaction.commit(committedRevision,
                                 retiredTracks,
                                 retiredEffects,
                                 retiredBuses,
                                 error))
            return false;

        const auto indexUpdates = editorManager.updateWindowLocations();
        engine.retireObjects(std::move(retiredTracks),
                             std::move(retiredEffects),
                             std::move(retiredBuses));

        auto* result = new juce::DynamicObject();
        auto transactionId = paramsObject->getProperty("transaction_id").toString().trim();
        if (transactionId.isEmpty())
            transactionId = "tx-" + juce::String((juce::int64) committedRevision);
        result->setProperty("ok", true);
        result->setProperty("transaction_id", transactionId);
        result->setProperty("graph_rev", (juce::int64) committedRevision);

        juce::Array<juce::var> appliedArray;
        for (const auto& id : appliedOpIds)
            appliedArray.add(id);
        result->setProperty("applied_op_ids", appliedArray);
        result->setProperty("closed_windows", closedWindows);
        result->setProperty("editor_index_updates", indexUpdates);

        auto* generations = new juce::DynamicObject();
        for (const auto& entry : newGenerations)
            generations->setProperty(juce::Identifier(entry.first),
                                     (juce::int64) entry.second);
        result->setProperty("new_instance_generations", juce::var(generations));
        result->setProperty("requires_full_rebuild", false);
        resultValue = juce::var(result);
        return true;
    };

    std::thread serverThread([&]
    {
        // The RPC thread owns the pointer. A timed-out callback can still finish
        // on the message thread, so publish its result with release/acquire.
        struct GraphPatchReceipt
        {
            juce::String id;
            std::atomic<int> activeOp { -1 };
            std::atomic<juce::int64> revision { -1 };
        };
        std::shared_ptr<GraphPatchReceipt> lastPatch;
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
                            result->setProperty("deviceName", engine.deviceName());
                            result->setProperty("outputLatencySamples", engine.outputLatencySamples());
                            result->setProperty("tracks", engine.trackCount());
                            result->setProperty("graph_rev",
                                                (juce::int64) engine.graphRevision());
                            result->setProperty("revision", revision.load());

                            auto* timingObj = new juce::DynamicObject();
                            timingObj->setProperty("total_ms", std::round(startupTiming.totalMs * 10.0) / 10.0);
                            timingObj->setProperty("manifest_ms", std::round(startupTiming.manifestMs * 10.0) / 10.0);
                            timingObj->setProperty("buses_ms", std::round(startupTiming.busesMs * 10.0) / 10.0);
                            timingObj->setProperty("tracks_ms", std::round(startupTiming.tracksMs * 10.0) / 10.0);
                            timingObj->setProperty("master_effects_ms", std::round(startupTiming.masterEffectsMs * 10.0) / 10.0);
                            timingObj->setProperty("open_ms", std::round(startupTiming.openMs * 10.0) / 10.0);
                            juce::Array<juce::var> trackTimings;
                            for (const auto& item : startupTiming.tracks)
                            {
                                auto* t = new juce::DynamicObject();
                                t->setProperty("index", item.index);
                                t->setProperty("name", item.name);
                                t->setProperty("type", item.type);
                                t->setProperty("ms", std::round(item.ms * 10.0) / 10.0);
                                trackTimings.add(juce::var(t));
                            }
                            timingObj->setProperty("tracks", trackTimings);
                            result->setProperty("startup_timing", juce::var(timingObj));

                            response = makeResponse(id, juce::var(result));
                        }
                    }
                    else if (method == "state")
                    {
                        auto* result = new juce::DynamicObject();
                        if (lastPatch != nullptr)
                        {
                            result->setProperty("last_patch_id", lastPatch->id);
                            result->setProperty("last_patch_rev", lastPatch->revision.load());
                        }
                        result->setProperty("playhead", (juce::int64) engine.playheadSamples());
                        result->setProperty("playing", engine.isPlaying());
                        result->setProperty("xruns", engine.xrunCount());
                        result->setProperty("recording", engine.isRecording());
                        result->setProperty("recordedFrames", (juce::int64) engine.recordedFrames());
                        result->setProperty("recordDropouts", engine.recordingDropouts());
                        result->setProperty("sampleRate", engine.sampleRate());
                        result->setProperty("blockSize", engine.blockSize());
                        result->setProperty("deviceName", engine.deviceName());
                        result->setProperty("outputLatencySamples", engine.outputLatencySamples());
                        result->setProperty("loopStart", (juce::int64) engine.loopStartSamples());
                        result->setProperty("loopEnd", (juce::int64) engine.loopEndSamples());
                        result->setProperty("masterPeak", engine.masterPeak());
                        result->setProperty("masterPeakL", engine.masterPeakL());
                        result->setProperty("masterPeakR", engine.masterPeakR());
                        result->setProperty("inputPeak", engine.inputPeak());
                        result->setProperty("revision", revision.load());
                        result->setProperty("graph_rev",
                                            (juce::int64) engine.graphRevision());
                        result->setProperty("renderLoad",
                                            (float) engine.renderLoad());
                        result->setProperty("peakRenderLoad",
                                            (float) engine.peakRenderLoad());
                        const auto budgetUs = engine.budgetUs();
                        result->setProperty("budgetUs", budgetUs);
                        result->setProperty("scheduler", engine.schedulerState());

                        const auto snapshot = engine.currentSnapshot();
                        juce::Array<juce::var> tracks;
                        juce::Array<juce::var> overloadedTracks;
                        for (int i = 0; i < engine.trackCount(); ++i)
                        {
                            const auto info = engine.trackInfo(i);
                            const auto lastRenderUs =
                                engine.trackLastRenderUs(i);
                            auto* track = new juce::DynamicObject();
                            if (snapshot != nullptr
                                && i >= 0
                                && i < (int) snapshot->tracks.size()
                                && snapshot->tracks[(size_t) i] != nullptr)
                            {
                                const auto& controlTrack = *snapshot->tracks[(size_t) i];
                                track->setProperty("uid", controlTrack.uid);
                                track->setProperty("source_generation",
                                                   (juce::int64) controlTrack.sourceGeneration);
                                juce::Array<juce::var> effects;
                                for (const auto& effect : controlTrack.effects)
                                {
                                    if (effect == nullptr)
                                        continue;
                                    auto* effectObject = new juce::DynamicObject();
                                    effectObject->setProperty("uid", effect->uid);
                                    effectObject->setProperty(
                                        "instance_generation",
                                        (juce::int64) effect->instanceGeneration);
                                    effectObject->setProperty("name", effect->name);
                                    effectObject->setProperty("plugin_path", effect->pluginPath);
                                    effects.add(juce::var(effectObject));
                                }
                                track->setProperty("effects", effects);
                            }
                            track->setProperty("name", info.name);
                            track->setProperty("peak", engine.trackPeak(i));
                            track->setProperty("notes", info.noteCount);
                            track->setProperty("gain", info.gain);
                            track->setProperty("pan", info.pan);
                            track->setProperty("mute", info.mute);
                            track->setProperty("lastRenderUs", lastRenderUs);
                            tracks.add(juce::var(track));
                            if (budgetUs > 0.0
                                && ! info.mute
                                && lastRenderUs > budgetUs * 0.55)
                                overloadedTracks.add(i);
                        }
                        result->setProperty("tracks", tracks);
                        result->setProperty("overloadedTracks", overloadedTracks);
                        const auto editorStatus = editorManager.statusObject();
                        syncTrackEditorOpenState(engine, editorStatus);
                        result->setProperty("editor", editorStatus);
                        response = makeResponse(id, juce::var(result));
                    }
                    else if (method == "offline_bounce")
                    {
                        const auto outWav =
                            params.getProperty("out_wav", {}).toString();
                        const auto stemsDir =
                            params.getProperty("stems_dir", {}).toString();
                        const auto durationValue =
                            params.getProperty("duration", {});
                        const auto duration = (double) durationValue;
                        const auto start =
                            (double) params.getProperty("start", 0.0);
                        const auto bitDepth =
                            (int) params.getProperty("bit_depth", 16);

                        juce::String parseError;
                        if (durationValue.isVoid()
                            || ! std::isfinite(duration)
                            || duration <= 0.0)
                        {
                            parseError = "duration must be greater than zero";
                        }
                        else if (! std::isfinite(start) || start < 0.0)
                        {
                            parseError = "start must be finite and non-negative";
                        }
                        else if (bitDepth != 16
                                 && bitDepth != 24
                                 && bitDepth != 32)
                        {
                            parseError = "bit_depth must be 16, 24, or 32";
                        }

                        std::vector<int> trackFilter;
                        const auto tracksValue =
                            params.getProperty("tracks", {});
                        if (parseError.isEmpty() && ! tracksValue.isVoid())
                        {
                            auto* tracksArray = tracksValue.getArray();
                            if (tracksArray == nullptr)
                            {
                                parseError = "tracks must be an array of integers";
                            }
                            else
                            {
                                for (const auto& item : *tracksArray)
                                {
                                    const auto numeric = (double) item;
                                    if (! std::isfinite(numeric)
                                        || numeric != std::floor(numeric))
                                    {
                                        parseError =
                                            "tracks must be an array of integers";
                                        break;
                                    }
                                    if (numeric < 0.0
                                        || numeric >= (double) engine.trackCount())
                                    {
                                        parseError =
                                            "track index out of range: "
                                            + juce::String(numeric);
                                        break;
                                    }
                                    const auto trackIndex = (int) numeric;
                                    trackFilter.push_back(trackIndex);
                                }
                            }
                        }

                        if (parseError.isNotEmpty())
                        {
                            response = makeError(id, -32602, parseError);
                        }
                        else
                        {
                            struct OfflineBounceRpcState
                            {
                                bool wasDeviceRunning = false;
                                bool deviceRestored = true;
                                bool success = false;
                                juce::String bounceError;
                                juce::String deviceError;
                                tsov::MixEngine::OfflineBounceResult bounce;
                            };
                            auto state = std::make_shared<OfflineBounceRpcState>();
                            juce::String releaseError;
                            const auto released = runOnMessageThread(
                                [state, &engine]
                                {
                                    state->wasDeviceRunning =
                                        engine.deviceRunning();
                                    if (state->wasDeviceRunning)
                                        engine.releaseDevice();
                                },
                                releaseError, 15000, "offline_bounce.release");
                            if (! released)
                            {
                                response = makeError(
                                    id,
                                    -32603,
                                    "message thread release: " + releaseError);
                            }
                            else
                            {
                                auto restorePending = state->wasDeviceRunning;
                                auto restoreDevice = [state,
                                                      &engine,
                                                      &restorePending]()
                                {
                                    if (! restorePending)
                                        return;
                                    restorePending = false;
                                    juce::String restoreThreadError;
                                    const auto ran = runOnMessageThread(
                                        [state, &engine]
                                        {
                                            state->deviceRestored =
                                                engine.openDevice(
                                                    state->deviceError);
                                        },
                                        restoreThreadError, 15000, "offline_bounce.restore");
                                    if (! ran)
                                    {
                                        state->deviceRestored = false;
                                        state->deviceError = restoreThreadError;
                                    }
                                    if (! state->deviceRestored)
                                        std::cerr
                                            << "offline_bounce device restore failed: "
                                            << state->deviceError
                                            << std::endl;
                                };
                                auto restoreGuard =
                                    std::unique_ptr<void,
                                                    std::function<void(void*)>>(
                                        (void*) 1,
                                        [&restoreDevice](void*)
                                        {
                                            restoreDevice();
                                        });
                                juce::ignoreUnused(restoreGuard);

                                tsov::MixEngine::OfflineBounceRequest request;
                                request.outWavPath = outWav;
                                request.stemsDirPath = stemsDir;
                                request.startSec = start;
                                request.durationSec = duration;
                                request.bitDepth = bitDepth;
                                request.tracksFilter = trackFilter;
                                try
                                {
                                    state->success = engine.offlineBounce(
                                        request,
                                        state->bounce,
                                        state->bounceError);
                                }
                                catch (const std::exception& exception)
                                {
                                    state->bounceError = exception.what();
                                }
                                catch (...)
                                {
                                    state->bounceError =
                                        "unknown offline bounce exception";
                                }
                                restoreDevice();

                                if (! state->success)
                                {
                                    response = makeError(
                                        id,
                                        -32603,
                                        state->bounceError.isNotEmpty()
                                            ? state->bounceError
                                            : "offline bounce failed");
                                }
                                else
                                {
                                    auto* result = new juce::DynamicObject();
                                    result->setProperty("ok", true);
                                    result->setProperty(
                                        "out_wav",
                                        state->bounce.outWavPath);
                                    result->setProperty(
                                        "stems_dir",
                                        state->bounce.stemsDirPath);
                                    juce::Array<juce::var> stems;
                                    for (const auto& stem : state->bounce.stems)
                                    {
                                        auto* stemObject =
                                            new juce::DynamicObject();
                                        stemObject->setProperty("track", stem.track);
                                        stemObject->setProperty("name", stem.name);
                                        stemObject->setProperty(
                                            "wav",
                                            stem.wavPath);
                                        stemObject->setProperty(
                                            "peak_dbfs",
                                            stem.peakDbfs);
                                        stemObject->setProperty(
                                            "rms_dbfs",
                                            stem.rmsDbfs);
                                        stems.add(juce::var(stemObject));
                                    }
                                    result->setProperty("stems", stems);
                                    result->setProperty(
                                        "duration",
                                        state->bounce.durationSec);
                                    result->setProperty(
                                        "sample_rate",
                                        state->bounce.sampleRate);
                                    result->setProperty(
                                        "elapsed_ms",
                                        state->bounce.elapsedMs);
                                    result->setProperty(
                                        "master_peak_dbfs",
                                        state->bounce.masterPeakDbfs);
                                    result->setProperty(
                                        "master_rms_dbfs",
                                        state->bounce.masterRmsDbfs);
                                    response = makeResponse(
                                        id,
                                        juce::var(result));
                                }
                            }
                        }
                    }
                    else if (method == "load_graph")
                    {
                        struct LoadGraphState
                        {
                            juce::var params;
                            juce::var result;
                            juce::String error;
                            int code = 0;
                        };
                        auto state = std::make_shared<LoadGraphState>();
                        state->params = params;
                        auto graphFunction =
                            std::make_shared<decltype(applyGraph)>(applyGraph);
                        juce::String uiError;
                        const auto ran = runOnMessageThread(
                            [state, graphFunction, &engine, &revision]
                        {
                            const auto current = revision.load(std::memory_order_acquire);
                            const auto expected = (juce::int64) state->params.getProperty(
                                "revision", current + 1);
                            if (expected < current)
                            {
                                state->code = -32001;
                                state->error = "stale revision: current="
                                             + juce::String(current);
                                return;
                            }

                            juce::String graphError;
                            const auto graph = state->params.getProperty("graph", juce::var());
                            if (! (*graphFunction)(graph, graphError))
                            {
                                state->code = -32602;
                                state->error = graphError;
                                return;
                            }

                            revision.store(juce::jmax(current + 1, expected));
                            auto* result = new juce::DynamicObject();
                            result->setProperty("ok", true);
                            result->setProperty("revision", revision.load());
                            result->setProperty("tracks", engine.trackCount());
                            result->setProperty("graph_rev",
                                                (juce::int64) engine.graphRevision());
                            state->result = juce::var(result);
                        }, uiError);
                        if (! ran)
                            response = makeError(id, -32603, "message thread: " + uiError);
                        else if (state->code != 0)
                            response = makeError(id, state->code, state->error);
                        else
                            response = makeResponse(id, state->result);
                    }
                    else if (method == "patch")
                    {
                        struct PatchState
                        {
                            juce::var params;
                            juce::var result;
                            juce::String error;
                            int code = 0;
                        };
                        auto state = std::make_shared<PatchState>();
                        state->params = params;
                        auto opsFunction =
                            std::make_shared<decltype(applyOps)>(applyOps);
                        juce::String uiError;
                        const auto ran = runOnMessageThread(
                            [state, opsFunction, &engine, &revision]
                        {
                            const auto current = revision.load(std::memory_order_acquire);
                            const auto expected = (juce::int64) state->params.getProperty(
                                "revision", current);
                            if (expected != current)
                            {
                                state->code = -32001;
                                state->error = "stale revision: expected="
                                             + juce::String(expected)
                                             + " current=" + juce::String(current);
                                return;
                            }

                            juce::String opError;
                            if (! (*opsFunction)(
                                    state->params.getProperty("ops", juce::var()),
                                    opError))
                            {
                                state->code = -32602;
                                state->error = opError;
                                return;
                            }

                            revision.fetch_add(1);
                            auto* result = new juce::DynamicObject();
                            result->setProperty("ok", true);
                            result->setProperty("revision", revision.load());
                            result->setProperty("graph_rev",
                                                (juce::int64) engine.graphRevision());
                            state->result = juce::var(result);
                        }, uiError);
                        if (! ran)
                            response = makeError(id, -32603, "message thread: " + uiError);
                        else if (state->code != 0)
                            response = makeError(id, state->code, state->error);
                        else
                            response = makeResponse(id, state->result);
                    }
                    else if (method == "graph_patch")
                    {
                        struct GraphPatchCallState
                        {
                            juce::var params;
                            juce::var result;
                            juce::String error;
                            bool ok = false;
                        };
                        auto state = std::make_shared<GraphPatchCallState>();
                        state->params = params;
                        auto patchFunction =
                            std::make_shared<decltype(applyGraphPatch)>(applyGraphPatch);
                        lastPatch = std::make_shared<GraphPatchReceipt>();
                        lastPatch->id = params.getProperty("transaction_id", {}).toString();
                        juce::String uiError;
                        const auto ran = runOnMessageThread([state, patchFunction, receipt = lastPatch]
                        {
                            state->ok = (*patchFunction)(state->params,
                                                         receipt->activeOp,
                                                         state->error,
                                                         state->result);
                            if (state->ok)
                                receipt->revision.store((juce::int64) state->result.getProperty("graph_rev", -1));
                        }, uiError, 15000, "graph_patch");
                        if (! ran)
                        {
                            const auto op = lastPatch->activeOp.load();
                            std::cerr << "[tsov-host] op=graph_patch phase="
                                      << (op == -2 ? "commit" : op == -1 ? "dispatch" : "stage")
                                      << " op_index=" << op
                                      << " graph_rev=" << engine.graphRevision() << std::endl;
                            response = makeError(id, -32603,
                                                 "message thread: " + uiError);
                        }
                        else if (! state->ok)
                        {
                            const auto code = state->error == "graph revision conflict"
                                            ? -32001
                                            : -32602;
                            response = makeError(id, code, state->error);
                        }
                        else
                        {
                            response = makeResponse(id, state->result);
                        }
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
                            const auto ran = runOnMessageThread([&engine]
                            {
                                engine.stop();
                                engine.releaseDevice();
                            }, uiError, 15000, "release_device");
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
                            struct AcquireState
                            {
                                bool opened = false;
                                juce::String error;
                            };
                            auto state = std::make_shared<AcquireState>();
                            juce::String uiError;
                            const auto ran = runOnMessageThread([state, &engine]
                            {
                                state->opened = engine.openDevice(state->error);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else
                            {
                                result->setProperty("ok", state->opened);
                                if (! state->opened)
                                    result->setProperty("error", state->error);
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
                            struct RecordStartState
                            {
                                juce::String path;
                                int channels = 1;
                                bool ok = false;
                                juce::String error;
                            };
                            auto state = std::make_shared<RecordStartState>();
                            state->path = path;
                            state->channels = channels;
                            juce::String uiError;
                            const auto ran = runOnMessageThread([state, &engine]
                            {
                                state->ok = engine.startRecording(
                                    juce::File(state->path),
                                    state->channels,
                                    state->error);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", state->ok);
                                result->setProperty("path", state->path);
                                if (! state->ok)
                                    result->setProperty("error", state->error);
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "record_stop")
                    {
                        juce::String uiError;
                        const auto ran = runOnMessageThread([&engine]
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
                        auto target = params.getProperty("target", {}).toString().toLowerCase();
                        if (target == "instrument")
                            target = "track";
                        const auto fxIndex = (int) params.getProperty("fx_index", 0);
                        const auto statePath = params.getProperty("state_path", {}).toString();
                        juce::String targetError;
                        const auto trackIndex = resolveEffectTargetIndex(params, target, targetError);
                        struct OpenEditorState
                        {
                            juce::String target;
                            int trackIndex = 0;
                            int fxIndex = 0;
                            juce::String statePath;
                            EditorManager::OpenResult opened;
                        };
                        auto state = std::make_shared<OpenEditorState>();
                        state->target = target;
                        state->trackIndex = trackIndex;
                        state->fxIndex = fxIndex;
                        state->statePath = statePath;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            juce::String uiError;
                            const auto ran = runOnMessageThread([state, &editorManager]
                            {
                                state->opened = editorManager.open(state->target,
                                                                   state->trackIndex,
                                                                   state->fxIndex,
                                                                   state->statePath);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else if (! state->opened.ok)
                            {
                                response = makeError(id, -32602, state->opened.error);
                            }
                            else
                            {
                                syncTrackEditorOpenState(
                                    engine, editorManager.statusObject());
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("already_open", state->opened.alreadyOpen);
                                result->setProperty("plugin", state->opened.plugin);
                                result->setProperty("state_path", state->opened.statePath);
                                result->setProperty("window_uid", state->opened.windowUid);
                                result->setProperty("owner_uid", state->opened.ownerUid);
                                result->setProperty("slot_uid", state->opened.slotUid);
                                result->setProperty("instance_generation",
                                                    (juce::int64) state->opened.instanceGeneration);
                                result->setProperty("window_count", state->opened.windowCount);
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "close_editor")
                    {
                        auto target = params.getProperty("target", {}).toString().toLowerCase();
                        if (target == "instrument")
                            target = "track";
                        juce::String targetError;
                        const auto trackIndex = target == "bus_effect"
                            ? resolveEffectTargetIndex(params, target, targetError)
                            : (int) params.getProperty("track", -1);
                        const auto fxIndex = (int) params.getProperty("fx_index", -1);
                        const auto all = (bool) params.getProperty("all", false);
                        struct CloseEditorState
                        {
                            juce::String target;
                            int trackIndex = -1;
                            int fxIndex = -1;
                            bool all = false;
                            int closed = 0;
                        };
                        auto state = std::make_shared<CloseEditorState>();
                        state->target = target;
                        state->trackIndex = trackIndex;
                        state->fxIndex = fxIndex;
                        state->all = all;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            juce::String uiError;
                            const auto ran = runOnMessageThread([state, &editorManager]
                            {
                                state->closed = editorManager.close(state->target,
                                                                    state->trackIndex,
                                                                    state->fxIndex,
                                                                    state->all);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else
                            {
                                syncTrackEditorOpenState(
                                    engine, editorManager.statusObject());
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("closed", state->closed);
                                result->setProperty("window_count", (int) editorManager.statusObject()
                                                                     .getProperty("count", 0));
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "editor_status")
                    {
                        auto editorStatus = std::make_shared<juce::var>();
                        juce::String uiError;
                        const auto ran = runOnMessageThread([editorStatus, &editorManager]
                        {
                            *editorStatus = editorManager.statusObject();
                        }, uiError);
                        if (ran)
                            syncTrackEditorOpenState(engine, *editorStatus);
                        response = ran
                            ? makeResponse(id, *editorStatus)
                            : makeError(id, -32603, "message thread: " + uiError);
                    }
                    else if (method == "apply_params")
                    {
                        const auto target = params.getProperty("target", {}).toString().toLowerCase();
                        const auto fxIndex = (int) params.getProperty("fx_index", 0);
                        const auto values = params.getProperty(juce::Identifier("params"), {});
                        juce::String targetError;
                        const auto trackIndex = resolveEffectTargetIndex(params, target, targetError);
                        struct ApplyParamsState
                        {
                            juce::String target;
                            int trackIndex = -1;
                            int fxIndex = 0;
                            juce::var values;
                            juce::String pluginName;
                            juce::String error;
                            bool builtinApplied = false;
                        };
                        auto state = std::make_shared<ApplyParamsState>();
                        state->target = target;
                        state->trackIndex = trackIndex;
                        state->fxIndex = fxIndex;
                        state->values = values;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            juce::String uiError;
                            const auto ran = runOnMessageThread([state, &engine]
                            {
                                juce::String pinError;
                                auto pin = engine.pinPlugin(state->target,
                                                            state->trackIndex,
                                                            state->fxIndex,
                                                            pinError,
                                                            true,
                                                            200);
                                if (pin == nullptr || ! pin->isValid())
                                {
                                    state->error = "plugin not found";
                                    return;
                                }

                                auto* slot = pin->getEffectSlot();
                                if (slot != nullptr && slot->builtin != nullptr)
                                {
                                    slot->builtin->setParams(state->values);
                                    state->pluginName = slot->name;
                                    state->builtinApplied = true;
                                    return;
                                }

                                auto* plugin = pin->getPlugin();
                                if (plugin == nullptr)
                                {
                                    state->error = "plugin not found";
                                    return;
                                }
                                if (state->target == "track" && pin->getTrack() != nullptr)
                                    state->pluginName = pin->getTrack()->name;
                                else if (slot != nullptr)
                                    state->pluginName = slot->name;
                                juce::String paramsError;
                                if (! tsov::PluginHost::applyParams(*plugin,
                                                                   state->values,
                                                                   paramsError))
                                    state->error = paramsError;
                            }, uiError);
                            if (! ran)
                                response = makeError(id, -32603, "message thread: " + uiError);
                            else if (state->error.isNotEmpty())
                                response = makeError(id, -32602, state->error);
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("plugin", state->pluginName);
                                result->setProperty("builtin", state->builtinApplied);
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
                        struct SaveStateState
                        {
                            juce::String target;
                            int trackIndex = -1;
                            int fxIndex = 0;
                            juce::String path;
                            juce::String pluginName;
                            juce::String error;
                        };
                        auto state = std::make_shared<SaveStateState>();
                        state->target = target;
                        state->trackIndex = trackIndex;
                        state->fxIndex = fxIndex;
                        state->path = path;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            juce::String uiError;
                            const auto ran = runOnMessageThread([state, &engine]
                            {
                                if (state->path.isEmpty())
                                {
                                    state->error = "state path required";
                                    return;
                                }
                                juce::String pinError;
                                auto pin = engine.pinPlugin(state->target,
                                                            state->trackIndex,
                                                            state->fxIndex,
                                                            pinError,
                                                            true,
                                                            200);
                                auto* plugin = pin != nullptr ? pin->getPlugin() : nullptr;
                                if (plugin == nullptr)
                                {
                                    state->error = "plugin not found";
                                    return;
                                }
                                auto* slot = pin->getEffectSlot();
                                if (state->target == "track" && pin->getTrack() != nullptr)
                                    state->pluginName = pin->getTrack()->name;
                                else if (slot != nullptr)
                                    state->pluginName = slot->name;
                                juce::String saveError;
                                if (! tsov::PluginHost::saveState(*plugin,
                                                                 juce::File(state->path),
                                                                 saveError))
                                    state->error = saveError;
                            }, uiError, 15000, "save_state");
                            if (! ran)
                                response = makeError(id, -32603, "message thread: " + uiError);
                            else if (state->error.isNotEmpty())
                                response = makeError(id, -32602, state->error);
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("plugin", state->pluginName);
                                result->setProperty("path", state->path);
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
                        struct LoadStateState
                        {
                            juce::String target;
                            int trackIndex = -1;
                            int fxIndex = 0;
                            juce::String path;
                            juce::String pluginName;
                            juce::String error;
                        };
                        auto state = std::make_shared<LoadStateState>();
                        state->target = target;
                        state->trackIndex = trackIndex;
                        state->fxIndex = fxIndex;
                        state->path = path;
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            juce::String uiError;
                            const auto ran = runOnMessageThread([state, &engine]
                            {
                                if (state->path.isEmpty())
                                {
                                    state->error = "state path required";
                                    return;
                                }
                                juce::String pinError;
                                auto pin = engine.pinPlugin(state->target,
                                                            state->trackIndex,
                                                            state->fxIndex,
                                                            pinError,
                                                            true,
                                                            200);
                                auto* plugin = pin != nullptr ? pin->getPlugin() : nullptr;
                                if (plugin == nullptr)
                                {
                                    state->error = "plugin not found";
                                    return;
                                }
                                auto* slot = pin->getEffectSlot();
                                if (state->target == "track" && pin->getTrack() != nullptr)
                                    state->pluginName = pin->getTrack()->name;
                                else if (slot != nullptr)
                                    state->pluginName = slot->name;
                                const auto stateFile = juce::File(state->path);
                                const auto stateBytes = stateFile.getSize();
                                const auto t0 = juce::Time::getMillisecondCounterHiRes();
                                juce::String loadError;
                                if (! tsov::PluginHost::loadState(*plugin,
                                                                 stateFile,
                                                                 loadError))
                                    state->error = loadError;
                                const auto elapsedMs =
                                    juce::Time::getMillisecondCounterHiRes() - t0;
                                if (state->error.isNotEmpty() || elapsedMs >= 1000.0)
                                {
                                    std::cerr << "[tsov-host] load_state track="
                                              << state->trackIndex
                                              << " bytes=" << stateBytes
                                              << " elapsed_ms=" << elapsedMs
                                              << (state->error.isNotEmpty()
                                                      ? (" error=" + state->error)
                                                      : juce::String())
                                              << std::endl;
                                }
                            }, uiError, 15000, "load_state");
                            if (! ran)
                                response = makeError(id, -32603, "message thread: " + uiError);
                            else if (state->error.isNotEmpty())
                                response = makeError(id, -32602, state->error);
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", true);
                                result->setProperty("plugin", state->pluginName);
                                result->setProperty("path", state->path);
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
                        auto ok = std::make_shared<bool>(false);
                        if (targetError.isNotEmpty())
                        {
                            response = makeError(id, -32602, targetError);
                        }
                        else
                        {
                            juce::String uiError;
                            const auto ran = runOnMessageThread(
                                [ok, &engine, target, trackIndex, fxIndex, bypass]
                            {
                                *ok = engine.setEffectBypass(target,
                                                             trackIndex,
                                                             fxIndex,
                                                             bypass);
                            }, uiError);
                            if (! ran)
                            {
                                response = makeError(id, -32603, "message thread: " + uiError);
                            }
                            else
                            {
                                auto* result = new juce::DynamicObject();
                                result->setProperty("ok", *ok);
                                result->setProperty("target", target);
                                result->setProperty("track", trackIndex);
                                result->setProperty("fx_index", fxIndex);
                                result->setProperty("bypass", bypass);
                                if (! *ok)
                                    result->setProperty("error", "effect not found");
                                response = makeResponse(id, juce::var(result));
                            }
                        }
                    }
                    else if (method == "shutdown")
                    {
                        juce::String uiError;
                        const auto ran = runOnMessageThread(
                            [&editorManager, &engine, &running, &listener]
                        {
                            editorManager.closeAll();
                            engine.stop();
                            engine.releaseDevice();
#if ! defined(_WIN32)
                            engine.close();
                            engine.clearTracks();
                            engine.clearBuses();
#endif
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
    engine.stop();
    engine.releaseDevice();
#if ! defined(_WIN32)
    engine.close();
    engine.clearTracks();
    engine.clearBuses();
#endif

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

#if defined(_WIN32)
    const std::vector<juce::String> args = commandLineArguments();
    const int argCount = (int) args.size();
#else
    std::vector<juce::String> args;
    args.reserve((size_t) argc);
    for (int i = 0; i < argc; ++i)
        args.emplace_back(juce::String::fromUTF8(argv[i]));
    const int argCount = argc;
#endif

    for (int i = 1; i < argCount; ++i)
    {
        const juce::String& arg = args[(size_t) i];
        if (arg == "--selftest") selfTest = true;
        else if (arg == "--list-devices") devices = true;
        else if (arg == "--run") run = true;
        else if (arg == "--scan-vst3") scanVst3Flag = true;
        else if (arg == "--plugin-test" && i + 1 < argCount) pluginTestPath = args[(size_t) ++i];
        else if (arg == "--plugin-live" && i + 1 < argCount)
        {
            pluginLivePath = args[(size_t) ++i];
            run = true;
        }
        else if (arg == "--plugin-editor" && i + 1 < argCount)
            pluginEditorPath = args[(size_t) ++i];
        else if (arg == "--mix-test" && i + 1 < argCount)
            mixTestPath = args[(size_t) ++i];
        else if (arg == "--mix-manifest" && i + 1 < argCount) mixManifestPath = args[(size_t) ++i];
        else if (arg == "--record" && i + 1 < argCount) recordPath = args[(size_t) ++i];
        else if (arg == "--state" && i + 1 < argCount) statePath = args[(size_t) ++i];
        else if (arg == "--tracks" && i + 1 < argCount) mixTracks = std::stoi(args[(size_t) ++i].toStdString());
        else if (arg == "--mix-gain" && i + 1 < argCount) mixGain = std::stod(args[(size_t) ++i].toStdString());
        else if (arg == "--crash-after" && i + 1 < argCount) crashAfter = std::stod(args[(size_t) ++i].toStdString());
        else if (arg == "--serve") serve = true;
        else if (arg == "--port" && i + 1 < argCount) ipcPort = std::stoi(args[(size_t) ++i].toStdString());
        else if (arg == "--monitor") monitorInput = true;
        else if (arg == "--input-channels" && i + 1 < argCount) inputChannels = std::stoi(args[(size_t) ++i].toStdString());
        else if (arg == "--device" && i + 1 < argCount)
        {
            const juce::String value = args[(size_t) ++i];
            if (value == "null") nullDevice = true;
            else deviceSubstring = value;
        }
        else if (arg == "--device-type" && i + 1 < argCount) deviceTypeSubstring = args[(size_t) ++i];
        else if (arg == "--duration" && i + 1 < argCount) duration = std::stod(args[(size_t) ++i].toStdString());
        else if (arg == "--tone" && i + 1 < argCount) toneHz = std::stod(args[(size_t) ++i].toStdString());
        else if (arg == "--gain" && i + 1 < argCount) gain = std::stod(args[(size_t) ++i].toStdString());
        else if (arg == "--sample-rate" && i + 1 < argCount) sampleRate = std::stod(args[(size_t) ++i].toStdString());
        else if (arg == "--block-size" && i + 1 < argCount) blockSize = std::stoi(args[(size_t) ++i].toStdString());
        else if (arg == "--note" && i + 1 < argCount) testNote = std::stoi(args[(size_t) ++i].toStdString());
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
            std::cerr << "unknown argument: " << arg.toStdString() << std::endl;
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
