"""
MakiAI — Text-to-Speech Service
Jarvis-like voice output using ElevenLabs API.
Falls back to Edge TTS (Microsoft Neural) when ElevenLabs quota is exceeded.

Flow:
  1. Try ElevenLabs API → generate audio → play via pygame
  2. On quota/error → fall back to Edge TTS → play via pygame
  3. Fire on_speaking_start before playback, on_speaking_end after

ElevenLabs free tier: 10,000 characters/month.
Edge TTS: free, Microsoft Neural voices, no quota.
"""

import os
import asyncio
import tempfile
import threading
from pathlib import Path
from typing import Callable

import pygame
from services.voice.audio_ducking import AudioDuckingService


class TTSService:
    """
    Text-to-Speech service for MakiAI.

    Primary:  ElevenLabs API — Jarvis-like voice quality.
    Fallback: edge-tts (Microsoft Neural) — free, always available.

    The on_speaking_start / on_speaking_end callbacks drive
    the GUI animation state (SPEAKING → IDLE).
    """

    def __init__(
        self,
        elevenlabs_api_key: str = "",
        voice_id: str = "",
        on_speaking_start: Callable[[], None] | None = None,
        on_speaking_end: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        use_fallback: bool = True,
    ):
        """
        Args:
            elevenlabs_api_key: ElevenLabs API key from .env
            voice_id:           ElevenLabs voice ID from .env
            on_speaking_start:  Called just before audio plays (→ SPEAKING state)
            on_speaking_end:    Called after audio finishes (→ IDLE state)
            on_error:           Called with error message string on failure
            use_fallback:       If True, falls back to Edge TTS on ElevenLabs failure
        """
        self.elevenlabs_api_key = elevenlabs_api_key
        self.voice_id = voice_id or "pNInz6obpgDQGcFmaJgB"  # Default: Adam (deep, clear)
        self.on_speaking_start = on_speaking_start or (lambda: None)
        self.on_speaking_end = on_speaking_end or (lambda: None)
        self.on_error = on_error or (lambda msg: print(f"[TTSService] Error: {msg}"))
        self.use_fallback = use_fallback
        self.on_spoke_audio: Callable[[str, bytes, str], None] | None = None
        self.ducker = AudioDuckingService(duck_ratio=0.30)

        # Voice engine selection (Default: direct edge-tts for zero latency)
        self.tts_engine = os.getenv("TTS_ENGINE", "edge-tts").lower()
        self.edge_voice = os.getenv("TTS_VOICE", "en-GB-RyanNeural")
        self.edge_rate = os.getenv("TTS_RATE", "+2%")
        self.edge_pitch = os.getenv("TTS_PITCH", "-8Hz")

        self._speaking = False
        self._last_spoke_time = 0.0
        self._elevenlabs_disabled = (self.tts_engine == "edge-tts")
        self._pygame_initialized = False
        self._init_pygame()

    # ─── Pygame Init ──────────────────────────────────────────────────────────

    def _init_pygame(self) -> None:
        """Initialize pygame mixer for audio playback, routing to VB-CABLE when available."""
        try:
            try:
                import pygame._sdl2.audio as sdl2_audio
                playback_devices = sdl2_audio.get_audio_device_names(False)
                cable_dev = next((d for d in playback_devices if "CABLE Input" in d), None)
            except Exception:
                cable_dev = None

            if cable_dev:
                pygame.mixer.init(frequency=22050, size=-16, channels=1, buffer=512, devicename=cable_dev)
                print(f"[TTSService] pygame mixer initialized on Virtual Cable: {cable_dev}")
            else:
                pygame.mixer.init(frequency=22050, size=-16, channels=1, buffer=512)
                print("[TTSService] pygame mixer initialized on default device.")
            self._pygame_initialized = True
        except Exception as e:
            print(f"[TTSService] pygame init failed: {e}")
            self._pygame_initialized = False

    # ─── Public API ──────────────────────────────────────────────────────────

    def speak(self, text: str) -> None:
        """
        Speak the given text aloud as a single continuous audio stream.
        Strips markdown formatting before speaking.
        Non-blocking — runs in background thread with zero pauses at periods.
        """
        if not text or not text.strip():
            return

        if self._speaking:
            return

        # Strip markdown so it isn't read aloud literally
        clean = self._strip_markdown(text)
        if not clean.strip():
            return

        thread = threading.Thread(
            target=self._speak_thread,
            args=(clean,),
            name="TTSThread",
            daemon=True,
        )
        thread.start()

    def speak_stream(self, sentence_generator) -> None:
        """
        Pipelined sentence stream TTS.
        Synthesizes and begins playing Sentence 1 immediately while sentences 2+
        are generated and synthesized in the background concurrently.
        """
        if self._speaking:
            return

        self._speaking = True
        self.on_speaking_start()

        thread = threading.Thread(
            target=self._speak_stream_thread,
            args=(sentence_generator,),
            name="TTSStreamThread",
            daemon=True,
        )
        thread.start()

    @staticmethod
    def _strip_markdown(text: str) -> str:
        """
        Remove markdown formatting so TTS doesn't read symbols aloud.
        Strips: **bold**, *italic*, `code`, # headers, - bullets, numbered lists symbols.
        """
        import re
        # Bold and italic
        text = re.sub(r'\*{1,3}(.*?)\*{1,3}', r'\1', text)
        # Code blocks and inline code
        text = re.sub(r'```[\s\S]*?```', '', text)
        text = re.sub(r'`([^`]+)`', r'\1', text)
        # Headers
        text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)
        # Bullet points — replace with pause
        text = re.sub(r'^\s*[-*•]\s+', '', text, flags=re.MULTILINE)
        # Numbered list markers — keep the text
        text = re.sub(r'^\s*\d+\.\s+', '', text, flags=re.MULTILINE)
        # Horizontal rules
        text = re.sub(r'^[-_*]{3,}$', '', text, flags=re.MULTILINE)
        # Links [text](url) → text
        text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
        # Extra blank lines
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text.strip()

    def update_credentials(self, api_key: str, voice_id: str) -> None:
        """
        Hot-swap ElevenLabs credentials without restarting.

        Args:
            api_key:  New ElevenLabs API key.
            voice_id: New voice ID.
        """
        self.elevenlabs_api_key = api_key
        self.voice_id = voice_id
        self._elevenlabs_disabled = False
        print("[TTSService] Credentials updated.")

    def is_speaking(self) -> bool:
        return self._speaking

    def is_speaking_or_recent(self, cooldown_seconds: float = 0.8) -> bool:
        import time
        return self._speaking or (time.time() - getattr(self, "_last_spoke_time", 0.0) < cooldown_seconds)

    def _synthesize_text(self, text: str) -> tuple[str | None, bool]:
        """Synthesize text using the best available engine (ElevenLabs -> Edge TTS -> SAPI5)."""
        clean = self._strip_markdown(text)
        if not clean:
            return None, False

        # Attempt 1: ElevenLabs
        if (
            not self._elevenlabs_disabled
            and self.elevenlabs_api_key
            and self.elevenlabs_api_key not in ("", "your_elevenlabs_api_key_here")
        ):
            tmp_path, success = self._generate_elevenlabs(clean)
            if success:
                return tmp_path, True

        # Attempt 2: Edge TTS fallback
        if self.use_fallback:
            tmp_path, success = self._generate_edge_tts(clean)
            if success:
                return tmp_path, True

        # Attempt 3: Windows Native SAPI5
        return self._generate_sapi5(clean)

    def _speak_stream_thread(self, sentence_generator) -> None:
        """Pipelined concurrent synthesis and gapless sequential playback."""
        import time
        import queue
        self._speaking = True
        self.on_speaking_start()

        audio_queue = queue.Queue(maxsize=15)
        temp_files_to_cleanup = []

        def producer():
            try:
                for sentence in sentence_generator:
                    if not self._speaking:
                        break
                    sentence_str = str(sentence).strip()
                    if not sentence_str:
                        continue
                    audio_path, success = self._synthesize_text(sentence_str)
                    if success and audio_path:
                        audio_queue.put(audio_path)
            except Exception as e:
                print(f"[TTSService] Stream producer error: {e}")
            finally:
                audio_queue.put(None)

        prod_thread = threading.Thread(target=producer, daemon=True, name="TTSProducerThread")
        prod_thread.start()

        try:
            try:
                self.ducker.duck()
            except Exception:
                pass

            while True:
                audio_path = audio_queue.get()
                if audio_path is None:
                    break
                temp_files_to_cleanup.append(audio_path)
                self._play_audio(audio_path)

        except Exception as e:
            self.on_error(f"TTS stream playback error: {e}")
        finally:
            try:
                self.ducker.unduck()
            except Exception:
                pass
            for p in temp_files_to_cleanup:
                try:
                    if Path(p).exists():
                        Path(p).unlink()
                except Exception:
                    pass
            self._speaking = False
            self._last_spoke_time = time.time()
            self.on_speaking_end()

    def _speak_thread(self, text: str) -> None:
        """
        Background thread: generate single continuous audio stream and play it.
        Guarantees natural prosody and zero stops at sentence periods.
        """
        import time
        self._speaking = True
        self.on_speaking_start()

        tmp_path, success = self._synthesize_text(text)

        try:
            if success and tmp_path:
                try:
                    with open(tmp_path, "rb") as af:
                        raw_bytes = af.read()
                    if getattr(self, "on_spoke_audio", None) and raw_bytes:
                        self.on_spoke_audio(text, raw_bytes, "mp3")
                except Exception as ex_audio:
                    print(f"[TTSService] on_spoke_audio notice: {ex_audio}")

                try:
                    self.ducker.duck()
                except Exception:
                    pass
                self._play_audio(tmp_path)
            else:
                print(f"\n[Maki speaks]: {text}\n")

        except Exception as e:
            self.on_error(f"TTS error: {e}")
        finally:
            try:
                self.ducker.unduck()
            except Exception:
                pass
            if tmp_path and Path(tmp_path).exists():
                try:
                    Path(tmp_path).unlink()
                except Exception:
                    pass
            self._speaking = False
            self._last_spoke_time = time.time()
            self.on_speaking_end()

    # ─── ElevenLabs ──────────────────────────────────────────────────────────

    def _generate_elevenlabs(self, text: str) -> tuple[str | None, bool]:
        """
        Generate audio using ElevenLabs API.

        Returns:
            (tmp_file_path, success) tuple.
        """
        try:
            from elevenlabs.client import ElevenLabs
            from elevenlabs import VoiceSettings

            client = ElevenLabs(api_key=self.elevenlabs_api_key)
            active_voice = self.voice_id or "pNInz6obpgDQGcFmaJgB"

            def _synthesize(v_id: str):
                return client.text_to_speech.convert(
                    voice_id=v_id,
                    text=text,
                    model_id="eleven_turbo_v2",       # Fastest model, lowest latency
                    voice_settings=VoiceSettings(
                        stability=0.5,
                        similarity_boost=0.75,
                        style=0.0,
                        use_speaker_boost=True,
                    ),
                )

            try:
                audio = _synthesize(active_voice)
            except Exception as e:
                err_lower = str(e).lower()
                # If custom voice is a library voice requiring paid plan (402), fallback to premade Adam voice
                if "402" in err_lower or "paid_plan_required" in err_lower or "library voices" in err_lower:
                    print(f"[TTSService] Custom voice '{active_voice}' requires paid tier. Falling back to default premade voice (Adam)...")
                    active_voice = "pNInz6obpgDQGcFmaJgB"
                    self.voice_id = active_voice
                    audio = _synthesize(active_voice)
                else:
                    raise e

            # Save to temp file
            tmp = tempfile.NamedTemporaryFile(
                suffix=".mp3", delete=False
            )
            for chunk in audio:
                if chunk:
                    tmp.write(chunk)
            tmp.close()

            print(f"[TTSService] ElevenLabs audio generated: {len(text)} chars")
            return tmp.name, True

        except Exception as e:
            error_str = str(e).lower()
            if "quota" in error_str or "limit" in error_str or "429" in error_str:
                self._elevenlabs_disabled = True
                print("[TTSService] ElevenLabs quota exceeded — switching to Edge TTS.")
            else:
                print(f"[TTSService] ElevenLabs error: {e}")
            return None, False

    # ─── Edge TTS Fallback ────────────────────────────────────────────────────

    def _generate_edge_tts(self, text: str) -> tuple[str | None, bool]:
        """
        Generate audio using Microsoft Edge TTS (free fallback).
        Uses a deep neural voice similar to Jarvis (en-US-GuyNeural).

        Returns:
            (tmp_file_path, success) tuple.
        """
        try:
            import edge_tts

            voice = "en-US-GuyNeural"

            tmp = tempfile.NamedTemporaryFile(
                suffix=".mp3", delete=False
            )
            tmp_path = tmp.name
            tmp.close()

            # edge-tts is async — run in a new event loop
            async def _generate():
                communicate = edge_tts.Communicate(
                    text=text,
                    voice=self.edge_voice,
                    rate=self.edge_rate,
                    pitch=self.edge_pitch,
                )
                await communicate.save(tmp_path)

            asyncio.run(_generate())
            print(f"[TTSService] Edge TTS audio generated.")
            return tmp_path, True

        except Exception as e:
            print(f"[TTSService] Edge TTS error: {e}")
            return None, False

    # ─── Windows Native SAPI5 Fallback ───────────────────────────────────────

    def _generate_sapi5(self, text: str) -> tuple[str | None, bool]:
        """
        Generate audio using Windows Native SAPI5 (100% offline, zero network drops).
        Uses British/American desktop voices (Hazel/David).

        Returns:
            (tmp_file_path, success) tuple.
        """
        try:
            import win32com.client
            import pythoncom

            pythoncom.CoInitialize()
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            file_stream = win32com.client.Dispatch("SAPI.SpFileStream")

            # Try to select British voice (Hazel) if available, otherwise default
            for i in range(voice.GetVoices().Count):
                v_desc = voice.GetVoices().Item(i).GetDescription()
                if "hazel" in v_desc.lower() or "great britain" in v_desc.lower():
                    voice.Voice = voice.GetVoices().Item(i)
                    break

            tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            tmp_path = tmp.name
            tmp.close()
            try:
                os.unlink(tmp_path)
            except Exception:
                pass

            file_stream.Open(tmp_path, 3)  # 3 = SSFMCreateForWrite
            voice.AudioOutputStream = file_stream
            voice.Speak(text)
            file_stream.Close()

            print("[TTSService] Windows SAPI5 audio generated (offline fallback).")
            return tmp_path, True
        except Exception as e:
            print(f"[TTSService] SAPI5 fallback error: {e}")
            return None, False
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass

    # ─── Audio Playback ───────────────────────────────────────────────────────

    def _play_audio(self, file_path: str) -> None:
        """
        Play an audio file using pygame mixer.
        Blocks until playback is complete.

        Args:
            file_path: Path to the .mp3 audio file.
        """
        if not self._pygame_initialized:
            print(f"[TTSService] pygame not available — skipping playback.")
            return

        try:
            pygame.mixer.music.load(file_path)
            pygame.mixer.music.play()

            # Wait for playback to finish
            while pygame.mixer.music.get_busy():
                pygame.time.wait(50)

        except Exception as e:
            print(f"[TTSService] Playback notice: {e}")
            # Try reinitializing pygame and retrying playback once
            self._init_pygame()
            try:
                pygame.mixer.music.load(file_path)
                pygame.mixer.music.play()
                while pygame.mixer.music.get_busy():
                    pygame.time.wait(50)
            except Exception as retry_err:
                print(f"[TTSService] Playback retry error: {retry_err}")
