"""AirPlay 音频 HTTP 流输出

将解码后的 PCM 音频数据转换为 HTTP 音频流，供小爱音箱播放。
支持两种输出格式:
- MP3: 兼容性好，适用于 L05B/L05C/LX06/L16A 等不支持 WAV 的音箱
- WAV: 零编码延迟，直接输出 PCM，适用于大多数音箱
"""

import asyncio
import logging
import queue
import struct
import subprocess
import threading
import time

from aiohttp import web

log = logging.getLogger("miplay")

# --- 队列参数 ---
# 每个 ALAC 包约 8ms (352 samples @ 44100Hz)
# 20 个包 ≈ 160ms 的缓冲上限
_QUEUE_MAXSIZE = 20


class AudioStreamServer:
    """HTTP 音频流服务器

    接收 PCM 音频数据，通过 HTTP 提供给小爱音箱播放。
    根据音箱型号选择 MP3 (ffmpeg 转码) 或 WAV (直接输出) 格式。
    """

    def __init__(self, hostname: str, port: int = 0, audio_format: str = "wav"):
        self.hostname = hostname
        self.port = port
        self._audio_format = audio_format  # "mp3" or "wav"
        self._app = web.Application()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

        # 音频数据队列 - 小队列 = 低延迟
        self._audio_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        self._sample_rate = 44100
        self._channels = 2
        self._sample_width = 2  # 16-bit
        self._active = False
        self._abort = False
        self._session_id = int(time.time())
        self._has_clients = False
        self._client_lock = threading.Lock()
        self._diagnostic_clients: dict[str, dict[str, int | str]] = {}
        self._diagnostic_generation_pending_high_water = 0
        self._diagnostic_queue_drops = 0

        self._setup_routes()

    def _setup_routes(self):
        if self._audio_format == "mp3":
            self._app.router.add_get("/airplay/stream.mp3", self._handle_stream_mp3)
        else:
            self._app.router.add_get("/airplay/stream.wav", self._handle_stream_wav)

    @property
    def stream_url(self) -> str:
        ext = "mp3" if self._audio_format == "mp3" else "wav"
        return f"http://{self.hostname}:{self.port}/airplay/stream.{ext}?sid={self._session_id}"

    def diagnostic_snapshot(self) -> dict[str, int | bool]:
        """Return queue and HTTP state used only by playback diagnostics."""
        with self._client_lock:
            pending_bytes = sum(
                int(client["pending_bytes"])
                for client in self._diagnostic_clients.values()
            )
            return {
                "active": self._active,
                "session_id": self._session_id,
                "queue_size": self._audio_queue.qsize(),
                "queue_maxsize": self._audio_queue.maxsize,
                "queue_drops": self._diagnostic_queue_drops,
                "client_count": len(self._diagnostic_clients),
                "pending_bytes": pending_bytes,
                "generation_pending_high_water_bytes": self._diagnostic_generation_pending_high_water,
            }

    def _diagnostic_client_started(self, client_id: str, stream_format: str) -> dict[str, int | bool]:
        with self._client_lock:
            self._diagnostic_clients[client_id] = {
                "format": stream_format,
                "pending_bytes": 0,
                "pending_high_water_bytes": 0,
            }
        return self.diagnostic_snapshot()

    def _diagnostic_pending_changed(self, client_id: str, byte_delta: int) -> None:
        with self._client_lock:
            client = self._diagnostic_clients.get(client_id)
            if client is None:
                return
            pending_bytes = max(0, int(client["pending_bytes"]) + byte_delta)
            client["pending_bytes"] = pending_bytes
            client["pending_high_water_bytes"] = max(
                int(client["pending_high_water_bytes"]),
                pending_bytes,
            )
            total_pending = sum(
                int(item["pending_bytes"])
                for item in self._diagnostic_clients.values()
            )
            self._diagnostic_generation_pending_high_water = max(
                self._diagnostic_generation_pending_high_water,
                total_pending,
            )

    def _diagnostic_client_ended(self, client_id: str) -> dict[str, int | str]:
        with self._client_lock:
            client = self._diagnostic_clients.pop(
                client_id,
                {
                    "format": "unknown",
                    "pending_bytes": 0,
                    "pending_high_water_bytes": 0,
                },
            )
            client["remaining_clients"] = len(self._diagnostic_clients)
            return client

    async def start(self):
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "0.0.0.0", self.port)
        await self._site.start()
        self.port = self._site._server.sockets[0].getsockname()[1]
        log.info(f"AirPlay 音频流服务器: http://{self.hostname}:{self.port} (格式: {self._audio_format})")

    async def stop(self):
        self._active = False
        try:
            self._audio_queue.put_nowait(None)
        except queue.Full:
            pass
        if self._runner:
            await self._runner.cleanup()

    def set_audio_params(self, sample_rate: int, channels: int, sample_width: int = 2):
        self._sample_rate = sample_rate
        self._channels = channels
        self._sample_width = sample_width

    def start_streaming(self):
        diagnostics_enabled = log.isEnabledFor(logging.DEBUG)
        previous_state = self.diagnostic_snapshot() if diagnostics_enabled else None
        self._active = True
        self._abort = False
        self._session_id = int(time.time())
        # 快速清空队列
        dropped_chunks = 0
        current_pending = 0
        while True:
            try:
                self._audio_queue.get_nowait()
                dropped_chunks += 1
            except queue.Empty:
                break
        if diagnostics_enabled:
            with self._client_lock:
                current_pending = sum(
                    int(client["pending_bytes"])
                    for client in self._diagnostic_clients.values()
                )
                self._diagnostic_generation_pending_high_water = current_pending
                self._diagnostic_queue_drops = 0
        log.info(f"音频流: 开始接收 PCM 数据 (格式: {self._audio_format})")
        if previous_state is not None:
            log.debug(
                "AirPlayDiag event=stream_start "
                f"previous_sid={previous_state['session_id']} current_sid={self._session_id} "
                f"dropped_chunks={dropped_chunks} "
                f"previous_queue_drops={previous_state['queue_drops']} "
                f"http_clients={previous_state['client_count']} "
                f"http_pending_bytes={previous_state['pending_bytes']} "
                f"previous_generation_pending_high_water_bytes="
                f"{previous_state['generation_pending_high_water_bytes']} "
                f"generation_pending_baseline_bytes={current_pending}"
            )

    def stop_streaming(self):
        self._active = False
        self._abort = True
        while True:
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                break
        try:
            self._audio_queue.put_nowait(None)
        except queue.Full:
            pass
        log.info("音频流: 停止接收 PCM 数据")

    def write_pcm(self, data: bytes):
        """写入 PCM 音频数据 — 非阻塞，队列满时丢弃旧数据"""
        if not self._active:
            return
        try:
            self._audio_queue.put_nowait(data)
        except queue.Full:
            # 丢弃最旧数据，保证新数据优先 (降低延迟)
            if log.isEnabledFor(logging.DEBUG):
                with self._client_lock:
                    self._diagnostic_queue_drops += 1
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._audio_queue.put_nowait(data)
            except queue.Full:
                pass

    # ============================================================
    # WAV 模式 — 直接输出 PCM，零编码延迟
    # ============================================================

    def _build_wav_header(self, data_size: int = 0x7FFFFF00) -> bytes:
        byte_rate = self._sample_rate * self._channels * self._sample_width
        block_align = self._channels * self._sample_width
        bits_per_sample = self._sample_width * 8
        return struct.pack(
            '<4sI4s4sIHHIIHH4sI',
            b'RIFF', data_size + 36, b'WAVE',
            b'fmt ', 16, 1, self._channels,
            self._sample_rate, byte_rate, block_align, bits_per_sample,
            b'data', data_size,
        )

    async def _handle_stream_wav(self, request: web.Request) -> web.StreamResponse:
        """WAV 模式: 直接输出 PCM 数据，零编码延迟

        使用专用写入线程从队列批量读取数据，通过 asyncio 事件写回 HTTP 响应，
        避免每个包都经过 asyncio.to_thread 的调度开销。
        """
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/wav",
                "Cache-Control": "no-cache, no-store",
                "Pragma": "no-cache",
                "Connection": "close",
                "Transfer-Encoding": "chunked",
            },
        )
        await response.prepare(request)

        # 关闭 Nagle 算法，让小包立即发送而不等待合并
        transport = request.transport
        if transport is not None:
            sock = transport.get_extra_info('socket')
            if sock is not None:
                import socket as _sock
                sock.setsockopt(_sock.IPPROTO_TCP, _sock.TCP_NODELAY, 1)

        diagnostics_enabled = log.isEnabledFor(logging.DEBUG)
        client_id = f"wav-{id(request):x}"
        client_state = (
            self._diagnostic_client_started(client_id, "wav")
            if diagnostics_enabled
            else None
        )
        with self._client_lock:
            self._has_clients = True
        self._abort = False  # 重置中断标志，允许续播

        log.info("AirPlay: 音箱开始拉取 WAV 音频流 (零编码延迟)")
        requested_sid = request.query.get("sid")
        if client_state is not None:
            log.debug(
                "AirPlayDiag event=http_start "
                f"client={client_id} format=wav "
                f"requested_sid_present={requested_sid is not None} "
                f"current_sid={self._session_id} "
                f"sid_match={requested_sid == str(self._session_id)} "
                f"http_clients={client_state['client_count']} "
                f"queue_size={client_state['queue_size']}"
            )

        # 使用 asyncio.Event 在写入线程和事件循环间通信
        loop = asyncio.get_event_loop()
        data_ready = asyncio.Event()
        pending_data: list[bytes] = []
        data_lock = threading.Lock()
        writer_done = False
        written_bytes = 0
        write_batches = 0

        def _reader_thread():
            """专用线程：从队列批量读取 PCM 并通知事件循环"""
            nonlocal writer_done
            empty_streak = 0
            try:
                while self._active and not self._abort:
                    try:
                        chunk = self._audio_queue.get(timeout=0.02)
                        if chunk is None:
                            break
                        batch_pending_bytes = len(chunk)
                        with data_lock:
                            pending_data.append(chunk)
                        # 批量读取更多数据 (减少唤醒次数)
                        for _ in range(11):
                            try:
                                extra = self._audio_queue.get_nowait()
                                if extra is None:
                                    break
                                batch_pending_bytes += len(extra)
                                with data_lock:
                                    pending_data.append(extra)
                            except queue.Empty:
                                break
                        if diagnostics_enabled:
                            self._diagnostic_pending_changed(client_id, batch_pending_bytes)
                        loop.call_soon_threadsafe(data_ready.set)
                        empty_streak = 0
                    except queue.Empty:
                        empty_streak += 1
                        # 3 秒无数据写入静音保持连接
                        if empty_streak > 100:
                            silence = b'\x00' * (self._sample_rate * self._channels * self._sample_width // 50)
                            with data_lock:
                                pending_data.append(silence)
                            if diagnostics_enabled:
                                self._diagnostic_pending_changed(client_id, len(silence))
                            loop.call_soon_threadsafe(data_ready.set)
                        continue
            except Exception as e:
                pass
            finally:
                writer_done = True
                loop.call_soon_threadsafe(data_ready.set)

        reader = threading.Thread(target=_reader_thread, daemon=True)
        reader.start()

        try:
            # 发送 WAV 头
            await response.write(self._build_wav_header())

            while not writer_done:
                await data_ready.wait()
                data_ready.clear()
                with data_lock:
                    chunks = pending_data[:]
                    pending_data.clear()
                if chunks:
                    batch_bytes = sum(len(chunk) for chunk in chunks)
                    if diagnostics_enabled:
                        self._diagnostic_pending_changed(client_id, -batch_bytes)
                    # 批量写入：合并所有 chunk 一次性写出
                    await response.write(b"".join(chunks))
                    written_bytes += batch_bytes
                    write_batches += 1
                    if diagnostics_enabled and write_batches % 100 == 0:
                        stream_state = self.diagnostic_snapshot()
                        log.debug(
                            "AirPlayDiag event=http_summary "
                            f"client={client_id} format=wav "
                            f"written_bytes={written_bytes} write_batches={write_batches} "
                            f"queue_size={stream_state['queue_size']} "
                            f"queue_drops={stream_state['queue_drops']} "
                            f"pending_bytes={stream_state['pending_bytes']} "
                            f"generation_pending_high_water_bytes="
                            f"{stream_state['generation_pending_high_water_bytes']}"
                        )
        except (ConnectionResetError, BrokenPipeError):
            log.info("AirPlay: 音箱断开 WAV 音频流连接")
        except Exception as e:
            pass
        finally:
            self._abort = True  # 通知 reader 线程退出
            client_summary = (
                self._diagnostic_client_ended(client_id)
                if diagnostics_enabled
                else None
            )
            with self._client_lock:
                self._has_clients = False

        try:
            await response.write_eof()
        except Exception:
            pass
        log.info("AirPlay: WAV 音频流结束")
        if client_summary is not None:
            log.debug(
                "AirPlayDiag event=http_end "
                f"client={client_id} format=wav written_bytes={written_bytes} "
                f"write_batches={write_batches} "
                f"connection_pending_high_water_bytes="
                f"{client_summary['pending_high_water_bytes']} "
                f"pending_bytes={client_summary['pending_bytes']} "
                f"remaining_clients={client_summary['remaining_clients']}"
            )
        return response

    # ============================================================
    # MP3 模式 — ffmpeg 实时转码 (用于不支持 WAV 的音箱)
    # ============================================================

    async def _handle_stream_mp3(self, request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/mpeg",
                "Cache-Control": "no-cache, no-store",
                "Pragma": "no-cache",
                "Connection": "close",
            },
        )
        await response.prepare(request)

        # 关闭 Nagle 算法
        transport = request.transport
        if transport is not None:
            sock = transport.get_extra_info('socket')
            if sock is not None:
                import socket as _sock
                sock.setsockopt(_sock.IPPROTO_TCP, _sock.TCP_NODELAY, 1)

        diagnostics_enabled = log.isEnabledFor(logging.DEBUG)
        client_id = f"mp3-{id(request):x}"
        client_state = (
            self._diagnostic_client_started(client_id, "mp3")
            if diagnostics_enabled
            else None
        )
        with self._client_lock:
            self._has_clients = True
        self._abort = False  # 重置中断标志，允许续播

        log.info("AirPlay: 音箱开始拉取 MP3 音频流")
        requested_sid = request.query.get("sid")
        if client_state is not None:
            log.debug(
                "AirPlayDiag event=http_start "
                f"client={client_id} format=mp3 "
                f"requested_sid_present={requested_sid is not None} "
                f"current_sid={self._session_id} "
                f"sid_match={requested_sid == str(self._session_id)} "
                f"http_clients={client_state['client_count']} "
                f"queue_size={client_state['queue_size']}"
            )

        import os
        ffmpeg_bin = "ffmpeg"
        if os.path.exists("ffmpeg.exe"):
            ffmpeg_bin = os.path.abspath("ffmpeg.exe")
        elif os.path.exists("bin/ffmpeg.exe"):
            ffmpeg_bin = os.path.abspath("bin/ffmpeg.exe")

        ffmpeg_cmd = [
            ffmpeg_bin,
            "-loglevel", "error",
            "-fflags", "+nobuffer+flush_packets",
            "-flags", "low_delay",
            "-f", "s16le",
            "-ar", str(self._sample_rate),
            "-ac", str(self._channels),
            "-i", "pipe:0",
            "-acodec", "libmp3lame",
            "-compression_level", "0",  # 最快编码速度
            "-ab", "128k",
            "-ac", "2",
            "-ar", "44100",
            "-flush_packets", "1",
            "-id3v2_version", "0",
            "-f", "mp3",
            "pipe:1"
        ]

        try:
            proc = subprocess.Popen(
                ffmpeg_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except FileNotFoundError:
            log.error("ffmpeg 未找到，无法转码音频流")
            if diagnostics_enabled:
                self._diagnostic_client_ended(client_id)
            with self._client_lock:
                self._has_clients = False
            await response.write_eof()
            return response

        def drain_stderr():
            try:
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    line_str = line.decode('utf-8', errors='ignore').strip()
                    if line_str and 'rror' in line_str:
                        pass
            except Exception:
                pass

        threading.Thread(target=drain_stderr, daemon=True).start()

        def feed_ffmpeg():
            empty_streak = 0
            try:
                while True:
                    try:
                        chunk = self._audio_queue.get(timeout=0.05)
                        if chunk is None:
                            break
                        proc.stdin.write(chunk)
                        # 批量喂数据
                        for _ in range(4):
                            try:
                                extra = self._audio_queue.get_nowait()
                                if extra is None:
                                    break
                                proc.stdin.write(extra)
                            except queue.Empty:
                                break
                        empty_streak = 0
                    except queue.Empty:
                        empty_streak += 1
                        if empty_streak > 40:
                            silence = b'\x00' * (self._sample_rate * self._channels * self._sample_width // 50)
                            try:
                                proc.stdin.write(silence)
                            except Exception:
                                break
                        continue
                    except (BrokenPipeError, OSError):
                        break
            except Exception as e:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        threading.Thread(target=feed_ffmpeg, daemon=True).start()

        # 从 ffmpeg stdout 读取并写给客户端
        try:
            while self._active and not self._abort:
                audio_data = await asyncio.to_thread(proc.stdout.read, 1024)
                if not audio_data or self._abort:
                    break
                await response.write(audio_data)
        except (ConnectionResetError, BrokenPipeError):
            log.info("AirPlay: 音箱断开 MP3 音频流连接")
        except Exception as e:
            pass
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass

        client_summary = (
            self._diagnostic_client_ended(client_id)
            if diagnostics_enabled
            else None
        )
        with self._client_lock:
            self._has_clients = False

        try:
            await response.write_eof()
        except Exception:
            pass
        log.info("AirPlay: MP3 音频流结束")
        if client_summary is not None:
            log.debug(
                "AirPlayDiag event=http_end "
                f"client={client_id} format=mp3 "
                f"remaining_clients={client_summary['remaining_clients']}"
            )
        return response
