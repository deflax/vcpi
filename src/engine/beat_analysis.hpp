#pragma once
#include <atomic>
#include <array>
#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <string>
#include <vector>
namespace juce { class AudioFormatReader; }

namespace vcpi {
struct BeatAnalysis {
    double bpm = 0, offset = 0, confidence = 0;
    std::shared_ptr<const std::vector<double>> phraseStarts{};
};
inline constexpr const char* beatAnalyzerVersion = "qm-dsp-e34a3cc188332ed7c33cd9257ef164de5b587191-grid-v3";
inline constexpr double minimumGridBpm = 60, maximumGridBpm = 200, minimumGridConfidence = 0.65;

// Non-real-time, bounded-memory analysis. Cancellation is observed while decoding
// and between bounded Queen Mary tracker windows; an interrupted result is unused.
BeatAnalysis analyzeBeats(juce::AudioFormatReader& reader, const std::atomic<bool>& cancel,
                          const std::string& path, std::optional<double> bpmHint = std::nullopt);

inline constexpr int deckSliceCount = 6;
// Sorted source-frame cuts; unused entries are -1. The callback returns
// false when the phrase is no longer current.
std::array<std::int64_t, deckSliceCount> analyzeLoopSlices(
    juce::AudioFormatReader& reader, std::int64_t first, std::int64_t end,
    double bpm, const std::function<bool()>& checkpoint);
} // namespace vcpi
