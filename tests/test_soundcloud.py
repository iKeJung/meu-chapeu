import asyncio
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from yt_dlp.extractor.soundcloud import SoundcloudIE, SoundcloudSearchIE

# The native voice encoder and bot credentials aren't needed for lookup tests.
with patch.dict(sys.modules, {"opus": Mock(), "logs": Mock()}), \
     patch.dict(os.environ, dict.fromkeys(["APPLICATION_ID", "API_TOKEN", "GOOGLE_API_TOKEN"], "test")), \
     patch.object(sys, "argv", ["tests"]):
    import media_fetcher as fetcher

LINK = "https://soundcloud.com/artist/song"
TRACK = dict(id="12345678", title="Example", duration=123.4, webpage_url=LINK,
             formats=[dict(url="https://example.invalid/test.mp3", vcodec="none", ext="mp3")])


class SoundCloudTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_and_concurrent_downloads(self):
        with patch.object(SoundcloudIE, "_real_extract", return_value=TRACK.copy()) as resolve:
            media = await fetcher.fetch_media_for_query(LINK + "?utm_source=share")
            self.assertEqual(media.duration, 124)
            self.assertEqual(media.id, "soundcloud-12345678")
            self.assertEqual(media.link, LINK)

            def save(ydl, filename, info):
                self.assertEqual(info["url"], TRACK["formats"][0]["url"])
                self.assertEqual(fetcher.Path(filename), media.file_path)
                media.file_path.touch()
                return True, True

            with patch.object(fetcher.yt_dlp.YoutubeDL, "dl", autospec=True, side_effect=save) as save_mock:
                await asyncio.gather(*(asyncio.to_thread(media.download) for _ in range(4)))
                save_mock.assert_called_once()
            resolve.assert_called_once_with(LINK)

    async def test_search(self):
        with patch.object(SoundcloudSearchIE, "_get_n_results",
                          return_value={"_type": "playlist", "entries": [TRACK.copy()]}) as search:
            media = await fetcher.fetch_media_for_query(" SC: artist song ")
            search.assert_called_once_with("artist song", 1)
            self.assertEqual(media.title, "Example")

    async def test_short_link(self):
        for location, expected in [(LINK + "?si=1", LINK), ("https://example.org/a/b", None)]:
            response = httpx.Response(302, headers={"location": location})
            with patch.object(fetcher._client, "get", return_value=response):
                self.assertEqual(await fetcher._soundcloud_target("https://on.soundcloud.com/abc"), expected)

    async def test_invalid_or_empty(self):
        with patch.object(fetcher, "_video_id_from_search") as youtube:
            for query in ("sc:", LINK + "/extra", "https://soundcloud.com/artist/sets/list"):
                self.assertIsNone(await fetcher.fetch_media_for_query(query))
            with patch.object(SoundcloudSearchIE, "_get_n_results", return_value={"_type": "playlist", "entries": []}):
                self.assertIsNone(await fetcher.fetch_media_for_query("sc: missing"))
            youtube.assert_not_called()

    async def test_slow_lookup_does_not_block_youtube(self):
        release = threading.Event()
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_lookup(target):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(2):
                raise AssertionError("event loop blocked")

        with patch.object(fetcher, "_soundcloud_media", slow_lookup), \
             patch.object(fetcher, "_video_id_from_search", AsyncMock(return_value=None)) as youtube:
            task = asyncio.create_task(fetcher.fetch_media_for_query(LINK))
            try:
                await started.wait()
                await fetcher.fetch_media_for_query("artist song")
                youtube.assert_awaited_once_with("artist song")
                self.assertFalse(task.done())
            finally:
                release.set()
                await task

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(fetcher, "_SAVE_DIR", fetcher.Path(folder.name)))
        for extractor in (SoundcloudIE, SoundcloudSearchIE):
            self.enterContext(patch.object(extractor, "initialize"))

    async def test_deferred_queue_response(self):
        client = Mock(UserInteractionHandler=object)
        http = Mock(get_user_voice_channel=AsyncMock(return_value="channel"))
        with patch.dict(sys.modules, {"client": client, "voice_client": Mock(), "http_client": http,
                                      "logs": Mock(), "media_fetcher": fetcher, "opus": Mock(),
                                      "config": Mock(config=fetcher.config)}):
            import music_player_bot as bot

        interaction = Mock(guild_id="guild", options={"query": LINK},
                           respond=AsyncMock(return_value=True), followup=AsyncMock())
        voice = Mock(channel_id="channel", closed=False, play_audio=AsyncMock())
        service = Mock(join_voice_channel=AsyncMock(return_value=voice))
        player = bot.MusicPlayerBot()
        with patch.object(SoundcloudIE, "_real_extract", return_value=TRACK.copy()), \
             patch.object(fetcher, "_download_soundcloud") as download:
            await player._handle_play(interaction, service)
            try:
                await asyncio.wait_for(self._wait_for_play(voice), timeout=2)
                interaction.respond.assert_awaited_once_with({"type": 5})
                interaction.followup.assert_awaited_once()
                self.assertIn(LINK, str(interaction.followup.call_args))
                download.assert_called_once()
            finally:
                player._remove_session("guild")

    async def _wait_for_play(self, voice):
        while not voice.play_audio.await_count:
            await asyncio.sleep(0.01)
