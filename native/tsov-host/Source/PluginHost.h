#pragma once

#include <juce_audio_processors/juce_audio_processors.h>

#include <vector>

namespace tsov
{
class PluginHost
{
public:
    struct Entry
    {
        juce::String name;
        juce::String manufacturer;
        juce::String path;
        juce::String format;
        juce::String identifier;
    };

    static juce::StringArray defaultSearchPaths();

    // Scans VST3 bundles below the given paths. Returns an empty vector on failure
    // and fills error.
    static std::vector<Entry> scan(const juce::StringArray& searchPaths, juce::String& error);

    // Loads the first VST3 class in the given bundle and renders a short note.
    // Returns a human-readable report; error is set on failure.
    static juce::String test(const juce::String& path,
                             double sampleRate,
                             int blockSize,
                             juce::String& error);

    // Creates the first VST3 class in the given bundle (caller owns it).
    static std::unique_ptr<juce::AudioPluginInstance> create(const juce::String& path,
                                                             double sampleRate,
                                                             int blockSize,
                                                             juce::String& error);

    // Releases cached JUCE AudioPluginFormatManager / PluginDescription entries.
    // Must be called before ScopedJuceInitialiser_GUI shuts down.
    static void clearCache();

    // Creates an effect and configures its main buses as stereo in/out.
    static std::unique_ptr<juce::AudioPluginInstance> createEffect(const juce::String& path,
                                                                   double sampleRate,
                                                                   int blockSize,
                                                                   juce::String& error);

    // Applies a JSON-style {key: normalisedValue} object to a plugin instance.
    // When warnings is non-null, unknown or non-numeric entries are recorded and skipped
    // instead of aborting plugin initialisation.
    static bool applyParams(juce::AudioPluginInstance& instance,
                            const juce::var& paramsObj,
                            juce::String& error,
                            juce::StringArray* warnings = nullptr);

    // VST3 state blob persistence (plugin preset/kit/multi lives here).
    static bool loadState(juce::AudioPluginInstance& instance,
                          const juce::File& file,
                          juce::String& error);
    static bool saveState(juce::AudioPluginInstance& instance,
                          const juce::File& file,
                          juce::String& error);
};
} // namespace tsov
