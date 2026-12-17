#include "PluginHost.h"

#include <cmath>
#include <mutex>
#include <string>
#include <unordered_map>

namespace tsov
{
namespace
{
struct PluginCache
{
    std::mutex mutex;
    std::unique_ptr<juce::AudioPluginFormatManager> formatManager;
    std::unordered_map<std::string, juce::PluginDescription> descriptions;
};

PluginCache& pluginCache()
{
    static PluginCache cache;
    return cache;
}

std::string normalizedPluginCacheKey(const juce::String& path)
{
    const auto file = juce::File(path);
    const auto canonical = file.exists() ? file.getFullPathName() : path.trim();
    return canonical.toLowerCase().toStdString();
}

juce::AudioPluginFormat* findVst3(juce::AudioPluginFormatManager& formats)
{
    for (int i = 0; i < formats.getNumFormats(); ++i)
        if (formats.getFormat(i)->getName().equalsIgnoreCase("VST3"))
            return formats.getFormat(i);
    return nullptr;
}

std::unique_ptr<juce::AudioPluginInstance> loadFirstClass(juce::AudioPluginFormatManager& formats,
                                                           const juce::String& path,
                                                           double sampleRate,
                                                           int blockSize,
                                                           juce::String& error)
{
    auto* vst3 = findVst3(formats);
    if (vst3 == nullptr)
    {
        error = "VST3 format not available";
        return {};
    }

    juce::OwnedArray<juce::PluginDescription> descriptions;
    vst3->findAllTypesForFile(descriptions, path);
    if (descriptions.isEmpty())
    {
        error = "no VST3 class found in " + path;
        return {};
    }

    return formats.createPluginInstance(*descriptions[0], sampleRate, blockSize, error);
}

bool configureStereoEffect(juce::AudioPluginInstance& instance, juce::String& error)
{
    instance.enableAllBuses();
    auto layout = instance.getBusesLayout();

    if (layout.inputBuses.isEmpty() || layout.outputBuses.isEmpty())
    {
        error = "effect has no main input/output bus";
        return false;
    }

    auto stereoLayout = layout;
    stereoLayout.inputBuses.set(0, juce::AudioChannelSet::stereo());
    stereoLayout.outputBuses.set(0, juce::AudioChannelSet::stereo());
    for (int i = 1; i < stereoLayout.inputBuses.size(); ++i)
        stereoLayout.inputBuses.set(i, juce::AudioChannelSet::disabled());
    for (int i = 1; i < stereoLayout.outputBuses.size(); ++i)
        stereoLayout.outputBuses.set(i, juce::AudioChannelSet::disabled());

    if (! instance.setBusesLayout(stereoLayout))
    {
        // Some VST3s refuse a whole-layout assignment but accept the individual
        // main-bus changes. Enable all buses first so an initially disabled main
        // bus is not left silently bypassed.
        instance.enableAllBuses();
        instance.disableNonMainBuses();
        instance.setChannelLayoutOfBus(true, 0, juce::AudioChannelSet::stereo());
        instance.setChannelLayoutOfBus(false, 0, juce::AudioChannelSet::stereo());
    }

    const auto inputs = instance.getTotalNumInputChannels();
    const auto outputs = instance.getTotalNumOutputChannels();
    if (inputs != 2 || outputs != 2)
    {
        error = "effect does not support stereo 2-in/2-out (reported "
              + juce::String(inputs) + "-in/" + juce::String(outputs) + "-out)";
        return false;
    }

    return true;
}

juce::String normalizeParamToken(const juce::String& text)
{
    juce::String out;
    auto prevUnderscore = true;
    for (int i = 0; i < text.length(); ++i)
    {
        const auto ch = juce::CharacterFunctions::toLowerCase(text[i]);
        const auto isAlnum = (ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9');
        if (isAlnum)
        {
            out << ch;
            prevUnderscore = false;
        }
        else if (! prevUnderscore)
        {
            out << '_';
            prevUnderscore = true;
        }
    }
    while (out.endsWithChar('_'))
        out = out.dropLastCharacters(1);
    return out;
}

juce::AudioProcessorParameter* findParameter(juce::AudioPluginInstance& instance,
                                             const juce::String& rawKey)
{
    const auto key = rawKey.trim();
    auto& parameters = instance.getParameters();

    if (key.isNotEmpty() && key.containsOnly("0123456789"))
    {
        const auto index = key.getIntValue();
        if (index >= 0 && index < parameters.size())
            return parameters[index];
    }

    for (auto* parameter : parameters)
    {
        if (parameter == nullptr)
            continue;

        if (auto* withId = dynamic_cast<juce::AudioProcessorParameterWithID*>(parameter))
            if (withId->paramID == key)
                return parameter;

        if (parameter->getName(256) == key)
            return parameter;
    }

    for (auto* parameter : parameters)
        if (parameter != nullptr && parameter->getName(256).trim().equalsIgnoreCase(key))
            return parameter;

    const auto token = normalizeParamToken(key);
    if (token.isNotEmpty())
    {
        juce::AudioProcessorParameter* byNameAndLabel = nullptr;
        int byNameAndLabelCount = 0;
        juce::AudioProcessorParameter* byName = nullptr;
        int byNameCount = 0;

        for (auto* parameter : parameters)
        {
            if (parameter == nullptr)
                continue;

            const auto name = parameter->getName(256).trim();
            const auto label = parameter->getLabel().trim();
            if (label.isNotEmpty() && normalizeParamToken(name + " " + label) == token)
            {
                byNameAndLabel = parameter;
                ++byNameAndLabelCount;
            }
            if (normalizeParamToken(name) == token)
            {
                byName = parameter;
                ++byNameCount;
            }
            else if (auto* withId = dynamic_cast<juce::AudioProcessorParameterWithID*>(parameter))
            {
                if (normalizeParamToken(withId->paramID) == token)
                {
                    byName = parameter;
                    ++byNameCount;
                }
            }
        }

        if (byNameAndLabelCount == 1)
            return byNameAndLabel;
        if (byNameCount == 1)
            return byName;
    }

    return nullptr;
}

struct ScopedPluginSuspension
{
    explicit ScopedPluginSuspension(juce::AudioProcessor& processorToSuspend)
        : processor(processorToSuspend)
    {
        processor.suspendProcessing(true);
    }

    ~ScopedPluginSuspension()
    {
        processor.suspendProcessing(false);
    }

    juce::AudioProcessor& processor;
};
} // namespace

juce::StringArray PluginHost::defaultSearchPaths()
{
    juce::StringArray paths;
    paths.add("C:/Program Files/Common Files/VST3");
    paths.add("D:/VST3");
    return paths;
}

std::vector<PluginHost::Entry> PluginHost::scan(const juce::StringArray& searchPaths, juce::String& error)
{
    juce::AudioPluginFormatManager formats;
    formats.addDefaultFormats();
    auto* vst3 = findVst3(formats);
    if (vst3 == nullptr)
    {
        error = "VST3 format not available";
        return {};
    }

    juce::FileSearchPath searchPath;
    for (const auto& path : searchPaths)
        searchPath.add(juce::File(path));

    juce::KnownPluginList known;
    juce::File deadMansPedal = juce::File::getSpecialLocation(juce::File::tempDirectory)
                                   .getChildFile("tsov-host-plugin-scan.txt");
    juce::PluginDirectoryScanner scanner(known, *vst3, searchPath, true, deadMansPedal, true);

    juce::String scanning;
    while (scanner.scanNextFile(true, scanning))
    {
    }

    std::vector<Entry> entries;
    for (const auto& desc : known.getTypes())
    {
        Entry entry;
        entry.name = desc.name;
        entry.manufacturer = desc.manufacturerName;
        entry.path = desc.fileOrIdentifier;
        entry.format = desc.pluginFormatName;
        entry.identifier = desc.createIdentifierString();
        entries.push_back(entry);
    }
    return entries;
}

juce::String PluginHost::test(const juce::String& path,
                              double sampleRate,
                              int blockSize,
                              juce::String& error)
{
    juce::AudioPluginFormatManager formats;
    formats.addDefaultFormats();
    auto instance = loadFirstClass(formats, path, sampleRate, blockSize, error);
    if (instance == nullptr)
        return {};

    instance->enableAllBuses();
    instance->prepareToPlay(sampleRate, blockSize);

    const int totalBlocks = (int) std::lround(sampleRate * 1.0 / blockSize);
    const int noteOffBlock = totalBlocks / 2;
    juce::AudioBuffer<float> buffer(2, blockSize);
    float peak = 0.0f;
    int nonZeroBlocks = 0;

    for (int block = 0; block < totalBlocks; ++block)
    {
        buffer.clear();
        juce::MidiBuffer midi;
        if (block == 0)
            midi.addEvent(juce::MidiMessage::noteOn(1, 60, 0.8f), 0);
        if (block == noteOffBlock)
            midi.addEvent(juce::MidiMessage::noteOff(1, 60), 0);

        instance->processBlock(buffer, midi);
        const auto blockPeak = buffer.getMagnitude(0, buffer.getNumSamples());
        peak = juce::jmax(peak, blockPeak);
        if (blockPeak > 0.000001f)
            ++nonZeroBlocks;
    }

    instance->releaseResources();

    juce::String report;
    report << "plugin=" << instance->getName() << "\n"
           << "path=" << path << "\n"
           << "sample_rate=" << sampleRate << "\n"
           << "block_size=" << blockSize << "\n"
           << "blocks=" << totalBlocks << "\n"
           << "output_channels=" << instance->getTotalNumOutputChannels() << "\n"
           << "parameters=" << instance->getParameters().size() << "\n"
           << "peak=" << juce::String(peak, 6) << "\n"
           << "non_zero_blocks=" << nonZeroBlocks << "\n"
           << "plugin_test=ok";
    return report;
}

std::unique_ptr<juce::AudioPluginInstance> PluginHost::create(const juce::String& path,
                                                              double sampleRate,
                                                              int blockSize,
                                                              juce::String& error)
{
    auto& cache = pluginCache();
    std::lock_guard<std::mutex> lock(cache.mutex);
    if (cache.formatManager == nullptr)
    {
        cache.formatManager = std::make_unique<juce::AudioPluginFormatManager>();
        cache.formatManager->addDefaultFormats();
    }

    const auto key = normalizedPluginCacheKey(path);
    auto it = cache.descriptions.find(key);
    if (it == cache.descriptions.end())
    {
        auto* vst3 = findVst3(*cache.formatManager);
        if (vst3 == nullptr)
        {
            error = "VST3 format not available";
            return {};
        }

        juce::OwnedArray<juce::PluginDescription> descriptions;
        vst3->findAllTypesForFile(descriptions, path);
        if (descriptions.isEmpty())
        {
            error = "no VST3 class found in " + path;
            return {};
        }

        it = cache.descriptions.emplace(key, *descriptions[0]).first;
    }

    return cache.formatManager->createPluginInstance(it->second, sampleRate, blockSize, error);
}

void PluginHost::clearCache()
{
    auto& cache = pluginCache();
    std::lock_guard<std::mutex> lock(cache.mutex);
    cache.descriptions.clear();
    cache.formatManager.reset();
}

std::unique_ptr<juce::AudioPluginInstance> PluginHost::createEffect(const juce::String& path,
                                                                   double sampleRate,
                                                                   int blockSize,
                                                                   juce::String& error)
{
    auto instance = create(path, sampleRate, blockSize, error);
    if (instance == nullptr)
        return {};

    if (! configureStereoEffect(*instance, error))
        return {};

    return instance;
}

bool PluginHost::applyParams(juce::AudioPluginInstance& instance,
                             const juce::var& paramsObj,
                             juce::String& error,
                             juce::StringArray* warnings)
{
    auto* object = paramsObj.getDynamicObject();
    if (object == nullptr)
    {
        error = "params must be a JSON object";
        return false;
    }

    std::vector<std::pair<juce::AudioProcessorParameter*, float>> updates;
    updates.reserve(object->getProperties().size());

    for (const auto& property : object->getProperties())
    {
        const auto key = property.name.toString();
        const auto& value = property.value;

        auto* parameter = findParameter(instance, key);
        if (parameter == nullptr)
        {
            if (warnings != nullptr)
            {
                warnings->add("skipped unknown parameter: " + key);
                continue;
            }
            error = "unknown parameter: " + key;
            return false;
        }

        float rawNormalised = 0.0f;
        if (value.isBool())
        {
            rawNormalised = ((bool) value) ? 1.0f : 0.0f;
        }
        else if (value.isInt() || value.isInt64() || value.isDouble())
        {
            rawNormalised = (float) (double) value;
        }
        else
        {
            if (warnings != nullptr)
            {
                warnings->add("skipped non-numeric parameter: " + key);
                continue;
            }
            error = "parameter '" + key + "' must be numeric";
            return false;
        }

        const auto normalised = juce::jlimit(0.0f, 1.0f, rawNormalised);
        updates.emplace_back(parameter, normalised);
    }

    for (const auto& update : updates)
        update.first->setValueNotifyingHost(update.second);

    return true;
}

bool PluginHost::loadState(juce::AudioPluginInstance& instance,
                           const juce::File& file,
                           juce::String& error)
{
    if (! file.existsAsFile())
    {
        error = "state file not found: " + file.getFullPathName();
        return false;
    }

    juce::MemoryBlock data;
    if (! file.loadFileAsData(data) || data.getSize() == 0)
    {
        error = "cannot read state file: " + file.getFullPathName();
        return false;
    }

    const ScopedPluginSuspension suspension(instance);
    instance.setStateInformation(data.getData(), (int) data.getSize());
    return true;
}

bool PluginHost::saveState(juce::AudioPluginInstance& instance,
                           const juce::File& file,
                           juce::String& error)
{
    file.getParentDirectory().createDirectory();
    juce::MemoryBlock data;
    instance.getStateInformation(data);
    if (data.getSize() == 0)
    {
        error = "plugin returned empty state";
        return false;
    }

    if (! file.replaceWithData(data.getData(), data.getSize()))
    {
        error = "cannot write state file: " + file.getFullPathName();
        return false;
    }
    return true;
}
} // namespace tsov
