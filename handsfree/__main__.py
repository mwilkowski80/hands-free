# handsfree/__main__.py
import logging
import sys
import threading
import time
import re

from .config import load_config
from .recorder import Recorder
from .transcriber import transcribe_audio
from .transcript_log import TranscriptLog, wav_duration_seconds
from . import utils
from .gui import HandsfreeGUI

logger = logging.getLogger("handsfree")


def _create_evdev_listener(config, on_activate):
    from .evdev_input import ComboDetector, DoubleTapDetector, EvdevKeyListener, parse_combo, parse_key_name

    if config["DOUBLE_PRESS_WINDOW_MS"] > 0:
        detector = DoubleTapDetector(
            parse_key_name(config["DOUBLE_PRESS_KEY"]),
            config["DOUBLE_PRESS_WINDOW_MS"] / 1000.0,
        )
        description = f"double-tap {config['DOUBLE_PRESS_KEY']} within {config['DOUBLE_PRESS_WINDOW_MS']} ms"
    else:
        detector = ComboDetector(parse_combo(config["KEYBOARD_SHORTCUT"]))
        description = f"keyboard shortcut {config['KEYBOARD_SHORTCUT']}"
    logger.info("Trigger: %s.", description)
    return EvdevKeyListener(detector, on_activate, description)


def _create_x11_listener(config, on_activate):
    from .hotkey import GlobalHotkeyListener, DoubleTapListener, parse_single_key

    if config["DOUBLE_PRESS_WINDOW_MS"] > 0:
        logger.info(
            "Trigger: double-tap %s within %d ms.",
            config["DOUBLE_PRESS_KEY"], config["DOUBLE_PRESS_WINDOW_MS"],
        )
        return DoubleTapListener(
            on_activate=on_activate,
            key=parse_single_key(config["DOUBLE_PRESS_KEY"]),
            window_ms=config["DOUBLE_PRESS_WINDOW_MS"],
        )
    logger.info("Trigger: keyboard shortcut %s.", config["KEYBOARD_SHORTCUT"])
    return GlobalHotkeyListener(shortcut=config["KEYBOARD_SHORTCUT"], on_activate=on_activate)


def main():
    # 1. Load config from .env
    config = load_config()

    # 2. Logging setup
    logging.basicConfig(
        level=config["LOG_LEVEL"],
        format="%(asctime)s:%(levelname)s:%(name)s:%(message)s"
    )
    logger.info("Starting handsfree application...")

    input_backend = utils.resolve_input_backend(config["HF_INPUT_BACKEND"])
    logger.info("Input backend: %s (HF_INPUT_BACKEND=%s).", input_backend, config["HF_INPUT_BACKEND"])
    if input_backend == "evdev":
        from . import evdev_input
        evdev_input.check_keyboard_access()
    typer = utils.create_typer(input_backend)

    transcript_log = None
    if config["HF_TRANSCRIPT_LOG_ENABLED"]:
        transcript_log = TranscriptLog(config["HF_TRANSCRIPT_LOG_PATH"])
        logger.info("Transcriptions are appended to %s.", transcript_log.path)

    # 3. Initialize Recorder
    recorder = Recorder(max_seconds=config["MAX_RECORD_SECONDS"])
    recorder.save_recordings = config["SAVE_RECORDINGS"]

    is_recording = False

    # 4. Create GUI (Tk + optional tray icon on Linux)
    gui = HandsfreeGUI()
    gui.set_status("IDLE")

    # 5. Callback for global hotkey (start/stop recording)
    def on_hotkey_triggered():
        nonlocal is_recording

        if not is_recording:
            logger.debug("Hotkey pressed -> START recording.")
            utils.play_sound(config["SOUND_START"])
            recorder.start_recording()
            is_recording = True
            gui.set_status("RECORDING")
        else:
            logger.debug("Hotkey pressed -> STOP recording.")
            audio_data = recorder.stop_recording()
            utils.play_sound(config["SOUND_STOP"])
            is_recording = False
            gui.set_status("PROCESSING")

            def worker():
                try:
                    # 1. Call transcriber
                    started = time.monotonic()
                    transcription = transcribe_audio(
                        audio_data,
                        whisper_url=config["WHISPER_URL"],
                        api_key=config["API_KEY"],
                        model=config["WHISPER_MODEL"],
                        language=config["WHISPER_LANGUAGE"],
                        mode=config["WHISPER_MODE"],
                        cli_command=config["WHISPER_CLI_COMMAND"],
                        cli_args=config["WHISPER_CLI_ARGS"]
                    )

                    transcribe_ms = int((time.monotonic() - started) * 1000)
                    raw_text = transcription

                    # 2. Post-process the text
                    transcription = transcription.strip()
                    if config["REPLACE_ALL_WHITESPACE_WITH_SPACE"]:
                        transcription = re.sub(r"\s+", " ", transcription)

                    logger.debug(f"Final transcription after transformations: '{transcription}'")

                    # 2b. Keep a JSONL record for later analysis (before typing,
                    #     so it is saved even if typing fails).
                    if transcript_log is not None and transcription:
                        try:
                            transcript_log.append(
                                text=transcription,
                                raw_text=raw_text,
                                language=config["WHISPER_LANGUAGE"],
                                model=config["WHISPER_MODEL"],
                                mode=config["WHISPER_MODE"],
                                audio_duration_s=wav_duration_seconds(audio_data),
                                transcribe_ms=transcribe_ms,
                            )
                        except OSError as e:
                            # Fallback: losing one log record must not block typing.
                            logger.error("Cannot write transcript log: %s: %s", type(e).__name__, e)

                    # 3. Optional delay
                    delay = config["TYPE_START_DELAY"]
                    if delay > 0:
                        logger.debug(f"Sleeping {delay}s before typing text.")
                        time.sleep(delay)

                    # 4. Type the text
                    utils.type_text(typer, transcription)

                except Exception as e:
                    # If something goes wrong, log it
                    logger.exception(f"Transcription worker error: {e}")

                finally:
                    # Always go back to IDLE, even if there's an error
                    gui.set_status("IDLE")

            # Run the worker in a separate thread
            threading.Thread(target=worker, daemon=True).start()

    # 6. Start the input listener in a thread (double-tap if configured,
    #    otherwise the legacy KEYBOARD_SHORTCUT combo).
    if input_backend == "evdev":
        listener = _create_evdev_listener(config, on_hotkey_triggered)
    else:
        listener = _create_x11_listener(config, on_hotkey_triggered)
    hotkey_thread = threading.Thread(target=listener.start, daemon=True)
    hotkey_thread.start()

    # 7. Clean shutdown callback
    def on_close():
        logger.info("Exiting handsfree...")
        if is_recording:
            recorder.stop_recording()
        recorder.terminate()
        listener.stop()
        typer.close()
        gui.close()
        sys.exit(0)

    gui.set_on_close_callback(on_close)

    # 8. Run the GUI main loop
    gui.run()

if __name__ == "__main__":
    main()
