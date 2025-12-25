import argparse
import os
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional, Set

import vlc
from PyQt5 import QtCore, QtGui, QtWidgets


class KTVPlayerWindow(QtWidgets.QMainWindow):
    """Fullscreen window that hosts the VLC video output."""

    def __init__(self, player: vlc.MediaPlayer) -> None:
        super().__init__()
        self.player = player
        self.setWindowTitle("KTV Player")
        self._build_ui()
        self._move_to_second_screen()

    def _build_ui(self) -> None:
        self.video_frame = QtWidgets.QFrame()
        self.video_frame.setStyleSheet("background-color: black;")
        layout = QtWidgets.QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.video_frame)
        container = QtWidgets.QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

    def _move_to_second_screen(self) -> None:
        app = QtWidgets.QApplication.instance()
        screens = app.screens() if app else []
        target = screens[1] if len(screens) > 1 else (screens[0] if screens else None)
        if target:
            geo = target.geometry()
            self.setGeometry(geo)
        self.showFullScreen()

    def bind_player_output(self) -> None:
        win_id = int(self.video_frame.winId())
        # Windows uses set_hwnd; other platforms use set_xwindow/set_nsobject.
        if sys.platform.startswith("win"):
            self.player.set_hwnd(win_id)
        elif sys.platform == "darwin":
            self.player.set_nsobject(win_id)
        else:
            self.player.set_xwindow(win_id)


class KTVController(QtCore.QObject):
    """Manages queue logic, VLC playback, and command handling."""

    queue_updated = QtCore.pyqtSignal()

    def __init__(self, media_dir: Path, poll_interval: float = 3.0) -> None:
        super().__init__()
        self.media_dir = media_dir
        self.poll_interval = poll_interval
        self.extensions = {
            ".mp4",
            ".mkv",
            ".avi",
            ".mp3",
            ".flac",
            ".wav",
            ".mov",
            ".m4a",
        }
        self.queue: List[Path] = []
        self.current_path: Optional[Path] = None
        self.played: Set[Path] = set()
        self.instance = vlc.Instance()
        self.player = self.instance.media_player_new()
        self.window = KTVPlayerWindow(self.player)
        self.window.bind_player_output()

        events = self.player.event_manager()
        events.event_attach(vlc.EventType.MediaPlayerEndReached, self._on_end_reached)
        events.event_attach(vlc.EventType.MediaPlayerEncounteredError, self._on_error)

        self._track_ids: List[int] = []
        self._karaoke_default_index = 1  # prefer second track (karaoke/伴唱)
        self._stop_flag = False

        self.refresh_queue(initial=True)
        self.play_next()
        self._start_command_thread()
        self._start_poll_timer()

    # ----- Queue management -----
    def _scan_media_dir(self) -> List[Path]:
        candidates = []
        if not self.media_dir.exists():
            return []
        for entry in os.scandir(self.media_dir):
            if not entry.is_file():
                continue
            ext = Path(entry.name).suffix.lower()
            if ext in self.extensions:
                candidates.append((entry.stat().st_mtime, Path(entry.path)))
        candidates.sort(key=lambda item: item[0])
        return [p for _, p in candidates]

    def refresh_queue(self, initial: bool = False) -> None:
        files = self._scan_media_dir()
        existing = set(self.queue) | self.played
        if self.current_path:
            existing.add(self.current_path)
        new_files = [p for p in files if p not in existing]
        if new_files:
            self.queue.extend(new_files)
            if not initial:
                print(f"[+] 新增 {len(new_files)} 首歌曲已加入队列")
            self.queue_updated.emit()

    def list_queue(self) -> None:
        print("\n=== 队列 ===")
        if self.current_path:
            print(f"0 - {self.current_path.name}")
        for idx, path in enumerate(self.queue, start=1):
            print(f"{idx} - {path.name}")
        if not self.current_path and not self.queue:
            print("(空队列)")
        print("============\n")

    def insert_song(self, display_index: int) -> None:
        if display_index <= 0:
            print("[!] 只能插队队列中的歌曲 (编号 >= 1)")
            return
        real_index = display_index - 1
        if real_index < 0 or real_index >= len(self.queue):
            print("[!] 插队编号无效")
            return
        song = self.queue.pop(real_index)
        self.queue.insert(0, song)
        print(f"[>] 插队成功: {song.name}")
        self.queue_updated.emit()

    # ----- Playback control -----
    def play_next(self) -> None:
        self.refresh_queue()
        if not self.queue:
            print("[=] 队列为空，等待新歌...")
            self.current_path = None
            return
        self.current_path = self.queue.pop(0)
        self.played.add(self.current_path)
        media = self.instance.media_new(str(self.current_path))
        self.player.set_media(media)
        self.player.play()
        print(f"[▶] 正在播放: {self.current_path.name}")
        # apply audio track shortly after playback starts so that tracks are available.
        QtCore.QTimer.singleShot(800, self._apply_default_audio_track)

    def skip(self) -> None:
        print("[→] 切到下一首")
        self.player.stop()
        QtCore.QTimer.singleShot(0, self.play_next)

    def toggle_audio_track(self) -> None:
        self._refresh_track_ids()
        if len(self._track_ids) < 2:
            print("[!] 没有发现两个音轨，无法切换")
            return
        current = self.player.audio_get_track()
        if current == self._track_ids[1]:
            target = self._track_ids[0]
            label = "原唱"
        else:
            target = self._track_ids[1]
            label = "伴唱"
        self.player.audio_set_track(target)
        print(f"[♪] 已切换音轨: {label}")

    def _apply_default_audio_track(self) -> None:
        self._refresh_track_ids()
        if len(self._track_ids) >= 2:
            target = self._track_ids[self._karaoke_default_index % len(self._track_ids)]
            self.player.audio_set_track(target)
            print("[♪] 默认伴唱音轨已设置")

    def _refresh_track_ids(self) -> None:
        desc = self.player.audio_get_track_description()
        tracks: List[int] = []

        if not desc:
            self._track_ids = []
            return

        # python-vlc can return either a ctypes linked list or a plain list of tuples.
        if isinstance(desc, list):
            for item in desc:
                tid = None
                if isinstance(item, tuple) and len(item) >= 2:
                    tid = item[0]
                else:
                    tid = getattr(item, "id", getattr(item, "i_id", None))
                if tid is None:
                    continue
                if tid != -1:
                    tracks.append(int(tid))
        else:
            node = desc
            while node:
                try:
                    tid = node.contents.i_id
                    if tid != -1:
                        tracks.append(int(tid))
                    node = node.contents.p_next
                except Exception:
                    break

        self._track_ids = tracks

    # ----- Event handlers -----
    def _on_end_reached(self, _event) -> None:
        QtCore.QTimer.singleShot(0, self.play_next)

    def _on_error(self, _event) -> None:
        print("[!] 播放出错，跳过")
        QtCore.QTimer.singleShot(0, self.play_next)

    # ----- Command handling -----
    def _start_command_thread(self) -> None:
        thread = threading.Thread(target=self._command_loop, daemon=True)
        thread.start()

    def _command_loop(self) -> None:
        help_text = "命令: a(切换音轨) | l(查看队列) | n(下一首) | s <编号>(插队) | e(退出)"
        print(help_text)
        while not self._stop_flag:
            try:
                line = input("> ").strip()
            except EOFError:
                break
            if not line:
                continue
            if line == "a":
                self.toggle_audio_track()
            elif line == "l":
                self.list_queue()
            elif line == "n":
                self.skip()
            elif line == "e":
                print("[x] 即将退出程序")
                self._stop_flag = True
                QtWidgets.QApplication.quit()
                break
            elif line.startswith("s"):
                parts = line.split()
                if len(parts) == 2 and parts[1].isdigit():
                    self.insert_song(int(parts[1]))
                else:
                    print("用法: s <编号>")
            else:
                print(help_text)

    # ----- Polling for new files -----
    def _start_poll_timer(self) -> None:
        self._poll_timer = QtCore.QTimer()
        self._poll_timer.setInterval(int(self.poll_interval * 1000))
        self._poll_timer.timeout.connect(self.refresh_queue)
        self._poll_timer.start()

    def stop(self) -> None:
        self._stop_flag = True
        self.player.stop()
        self.instance.release()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Simple command-line controlled KTV player (PyQt5 + VLC)")
    parser.add_argument(
        "media_dir",
        type=Path,
        help="歌曲目录，程序会按时间排序自动播放",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=3.0,
        help="轮询新文件的秒数，默认 3s",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    media_dir: Path = args.media_dir
    if not media_dir.exists() or not media_dir.is_dir():
        print(f"目录不存在: {media_dir}")
        sys.exit(1)

    app = QtWidgets.QApplication(sys.argv)
    controller = KTVController(media_dir=media_dir, poll_interval=args.poll)
    exit_code = app.exec_()
    controller.stop()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
