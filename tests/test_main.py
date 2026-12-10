import unittest
from unittest.mock import Mock, patch
import asyncio

import main


class MainTestCase(unittest.TestCase):
    def test_accepts_supported_youtube_urls(self) -> None:
        cases = [
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
            "https://www.youtube.com/embed/dQw4w9WgXcQ",
            "https://m.youtube.com/shorts/dQw4w9WgXcQ",
        ]

        for url in cases:
            with self.subTest(url=url):
                self.assertEqual(main.extract_video_id_from_url(url), "dQw4w9WgXcQ")

    def test_rejects_invalid_urls(self) -> None:
        cases = [
            "https://example.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=invalid",
            "not-a-url",
        ]

        for url in cases:
            with self.subTest(url=url):
                self.assertIsNone(main.extract_video_id_from_url(url))

    def test_validates_video_id_format(self) -> None:
        self.assertTrue(main.is_valid_video_id("dQw4w9WgXcQ"))
        self.assertFalse(main.is_valid_video_id("invalid"))

    def test_get_transcript_returns_serialized_transcript(self) -> None:
        transcript = Mock()
        transcript.language = "en"
        transcript.to_raw_data.return_value = [
            {"text": "Hello"},
            {"text": "world"},
        ]

        with patch("main.fetch_best_transcript", return_value=transcript):
            result = asyncio.run(main.get_transcript("dQw4w9WgXcQ"))

        self.assertEqual(
            result,
            {
                "videoId": "dQw4w9WgXcQ",
                "text": "Hello world",
                "source": "youtube_transcript_api",
                "language": "en",
            },
        )

    def test_default_language_selection(self):
        def track(code, generated=False):
            return Mock(language_code=code, is_generated=generated)
        fr, pl, en, asr = track("fr"), track("pl"), track("en"), track("fr", True)
        cases = [
            ([en, pl, fr], "fr", None, fr),
            ([en, pl, asr, fr], "", None, fr),
            ([en, pl], "de", None, pl),
            ([en, pl], "", None, pl),
            ([en, pl, asr], "de", None, pl),
            ([en, pl, asr], "fr", ["en"], en),
            ([asr, track("en", True), pl], "", None, pl),
            ([en, pl, fr], "fr-CA", None, fr),
        ]
        for tracks, audio, requested, expected in cases:
            for order in (tracks, list(reversed(tracks))):
                with self.subTest(audio=audio, requested=requested, tracks=order):
                    self.assertIs(main.select_track("iiC-E8vl7Fw", order, audio, requested), expected)
        with self.assertRaises(main.NoTranscriptFound):
            main.select_track("iiC-E8vl7Fw", [en, fr], "", None)

    def test_player_metadata_ignores_default_dub(self):
        player = {"streamingData": {"adaptiveFormats": [
            {"audioTrack": {"id": "en.1", "audioIsDefault": True}},
            {"audioTrack": {"id": "de.4", "displayName": "German (original)"}},
        ]}}
        self.assertEqual(main.player_audio_language(player), "de")
        player["videoDetails"] = {"defaultAudioLanguage": "fr-CA"}
        self.assertEqual(main.player_audio_language(player), "fr-ca")

    def test_get_transcript_from_url_uses_extracted_video_id(self) -> None:
        transcript = Mock()
        transcript.language = "en"
        transcript.to_raw_data.return_value = [{"text": "Hello"}]

        with patch("main.fetch_best_transcript", return_value=transcript):
            result = asyncio.run(main.get_transcript_from_url("https://youtu.be/dQw4w9WgXcQ"))

        self.assertEqual(
            result,
            {
                "videoId": "dQw4w9WgXcQ",
                "text": "Hello",
                "source": "youtube_transcript_api",
                "language": "en",
            },
        )


if __name__ == "__main__":
    unittest.main()
