"""整图解码共享缓存相关测试。

覆盖本次改造的核心承诺：
1. 上传校验的一次 Pillow 整图解码即两台执行器共用的缓存，掉线补片复用；
2. 每个任务至多一份整图像素缓存，瓦片像素/尺寸与原图裁切区域逐字节一致；
3. 多线程并发裁切 + 写 PNG 安全且结果正确；
4. lease 引用计数与 retire/close 生命周期；
5. 换图后旧缓存等在途裁切取完像素才释放，旧瓦片写入原任务目录并可验收，
   空闲执行器直接开切新图，新任务 decode_count 仍为 1。

运行：python -I tests/run_tests.py
"""

from __future__ import annotations

import io
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from PIL import Image

from app.coordinator import DELIVERED, Coordinator
from app.image_cache import PixelCache
from app.tiler import build_grid
from app.worker import SimulatedWorker
from app.web import create_app


# ---------------------------------------------------------------- 辅助
def make_pattern_image(path: str, width: int, height: int) -> None:
    """生成确定性 RGB 渐变/条纹图，任一通道或裁切错位都会被比对发现。"""
    pixels = bytearray(width * height * 3)
    i = 0
    for y in range(height):
        for x in range(width):
            pixels[i] = (x * 7 + y * 13) & 0xFF
            pixels[i + 1] = (x * 3 + y * 5 + 40) & 0xFF
            pixels[i + 2] = ((x ^ y) * 11 + 20) & 0xFF
            i += 3
    Image.frombytes("RGB", (width, height), bytes(pixels)).save(path, format="PNG")


def make_solid_image(path: str, width: int, height: int, color) -> None:
    Image.new("RGB", (width, height), color).save(path, format="PNG")


def wait_until(condition, timeout=15.0, interval=0.02, label=""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(interval)
    raise AssertionError(f"等待超时: {label}")


def start_system(tempdir: str, delay: float = 0.01,
                 heartbeat_timeout: float = 10.0):
    coord = Coordinator(heartbeat_timeout=heartbeat_timeout)
    coord.add_worker("worker-1", "执行器 A", delay)
    coord.add_worker("worker-2", "执行器 B", delay)
    for wid in coord.workers:
        SimulatedWorker(wid, coord).start()
    coord.start_reaper()
    return coord


def load_direct_job(coord: Coordinator, job_dir: str, src: str,
                    width: int, height: int, job_id: str) -> str:
    os.makedirs(os.path.join(job_dir, "tiles"), exist_ok=True)
    return coord.load_job(
        image_path=src,
        source_filename=os.path.basename(src),
        job_dir=job_dir,
        width=width,
        height=height,
        job_id=job_id,
    )


def reference_crop_bytes(src: str, spec) -> tuple[bytes, tuple[int, int]]:
    with Image.open(src) as im:
        im.load()
        crop = im.crop((spec.left, spec.upper, spec.right, spec.lower))
        return crop.tobytes(), crop.size


# ------------------------------------------------------------ 像素一致性
class PixelFidelityTests(unittest.TestCase):
    def test_delivered_tiles_pixel_equal_source_crop(self):
        with tempfile.TemporaryDirectory(prefix="cache-pixel-") as d:
            src = os.path.join(d, "source.png")
            make_pattern_image(src, 542, 296)  # 4? 3 列 x 2 行，含边缘
            job_dir = os.path.join(d, "job")
            coord = start_system(d, delay=0.005)
            try:
                load_direct_job(coord, job_dir, src, 542, 296, "pixel-job")
                wait_until(
                    lambda: all(t.state == DELIVERED for t in coord.tiles.values()),
                    timeout=15, label="全部交付",
                )
                self.assertEqual(coord.snapshot()["job"]["decode_count"], 1)
                for tid, tile in coord.tiles.items():
                    path = tile.output_path
                    self.assertTrue(path and os.path.exists(path), tid)
                    with Image.open(path) as out:
                        self.assertEqual(out.format, "PNG")
                        self.assertEqual(out.size, (tile.spec.width, tile.spec.height))
                        got = out.tobytes()
                    expected, ref_size = reference_crop_bytes(src, tile.spec)
                    self.assertEqual(ref_size, (tile.spec.width, tile.spec.height))
                    self.assertEqual(got, expected, f"{tid} 像素与原图裁切区域不一致")
            finally:
                coord.stop()


# ------------------------------------------------------------ 缓存单元/并发
class PixelCacheTests(unittest.TestCase):
    def test_decode_once_and_stats(self):
        with tempfile.TemporaryDirectory(prefix="cache-unit-") as d:
            src = os.path.join(d, "source.png")
            make_pattern_image(src, 256, 256)
            cache = PixelCache.decode(src, job_id="u1")
            self.assertEqual(cache.decode_count, 1)
            self.assertEqual((cache.width, cache.height, cache.mode), (256, 256, "RGB"))
            self.assertEqual(cache.buffer_bytes, 256 * 256 * 3)
            self.assertFalse(cache.released)
            cache.close()
            self.assertTrue(cache.released)

    def test_lease_keeps_cache_alive_until_release(self):
        with tempfile.TemporaryDirectory(prefix="cache-lease-") as d:
            src = os.path.join(d, "source.png")
            make_pattern_image(src, 300, 200)
            specs = build_grid(300, 200)
            cache = PixelCache.decode(src, job_id="lease-job")

            lease = cache.acquire()
            cache.retire()  # 已退休，但有在途 lease -> 不能关闭
            self.assertTrue(cache.retired)
            self.assertFalse(cache.released)
            self.assertEqual(cache.active_leases, 1)

            tile = lease.crop(specs[0])  # 退休后仍可完成裁切
            self.assertEqual(tile.size, (256, 200))  # 首片右/下边缘? 300x200 -> 256x200
            tile.close()
            lease.release()
            self.assertTrue(cache.released)
            self.assertEqual(cache.active_leases, 0)

            with self.assertRaises(RuntimeError):
                cache.acquire()

    def test_concurrent_crop_and_save_are_correct(self):
        with tempfile.TemporaryDirectory(prefix="cache-conc-") as d:
            src = os.path.join(d, "source.png")
            make_pattern_image(src, 1024, 1024)  # 4x4 = 16 片
            out_dir = os.path.join(d, "tiles")
            os.makedirs(out_dir, exist_ok=True)
            specs = build_grid(1024, 1024)
            cache = PixelCache.decode(src, job_id="conc-job")
            errors: list[Exception] = []
            barrier = threading.Barrier(8)

            def worker(thread_idx: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    # 每个线程都把全部瓦片裁一遍并写 PNG，制造 crop 与 save 并发
                    for i, spec in enumerate(specs):
                        tile = cache.crop(spec)
                        out_path = os.path.join(
                            out_dir, f"t{thread_idx}_{spec.filename}"
                        )
                        tile.save(out_path, format="PNG")
                        with Image.open(out_path) as check:
                            self_img = check.tobytes()
                        expected, _ = reference_crop_bytes(src, spec)
                        if self_img != expected:
                            raise AssertionError(f"线程{thread_idx} 瓦片 {spec.tile_id} 像素不符")
                        tile.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60)
            self.assertFalse(errors, f"并发裁切/写盘出错: {errors}")
            self.assertFalse(any(t.is_alive() for t in threads))
            cache.close()


# ------------------------------------------------------------ HTTP 全链路：只解码一次
class SharedDecodeApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.mkdtemp(prefix="cache-api-")
        self.app = create_app(
            data_dir=self.tempdir, heartbeat_timeout=5.0, worker_delay=0.01
        )
        self.client = self.app.test_client()
        self.coord = self.app.coord

    def tearDown(self):
        self.coord.stop()

    def _upload_rgb(self, width=542, height=296, name="survey.png"):
        buf = io.BytesIO()
        make_pattern_image_bytes(buf, width, height)
        buf.seek(0)
        return self.client.post(
            "/api/jobs",
            data={"image": (buf, name)},
            content_type="multipart/form-data",
        )

    def test_upload_decode_is_the_single_shared_decode(self):
        real_open = Image.open
        with mock.patch("PIL.Image.open", wraps=real_open) as mocked_open:
            r = self._upload_rgb()
            self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
            self.assertEqual(r.get_json()["decode_count"], 1)

            wait_until(
                lambda: self.client.get("/api/state")
                .get_json()["job"]["counts"][DELIVERED] == 6,
                timeout=15, label="6 片全部交付",
            )

            source_opens = [
                c for c in mocked_open.call_args_list
                if c.args and isinstance(c.args[0], str)
                and os.path.basename(c.args[0]) == "source.png"
            ]
        # 上传校验解码恰好一次；worker 全程只 crop 缓存，不再打开原图
        self.assertEqual(len(source_opens), 1,
                         f"原图被打开/解码 {len(source_opens)} 次: {source_opens}")

        snap = self.client.get("/api/state").get_json()
        self.assertEqual(snap["job"]["decode_count"], 1)
        cc = snap["job"]["pixel_cache"]
        self.assertEqual(cc["decode_count"], 1)
        self.assertEqual((cc["width"], cc["height"]), (542, 296))
        # 切完后缓存已回收
        wait_until(lambda: self.coord._image_cache.released,
                   timeout=5, label="完成后缓存释放")

        # 页面展示整图解码次数
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("整图解码次数", page)
        self.assertIn("decode_count", page)


def make_pattern_image_bytes(buf: io.BytesIO, width: int, height: int) -> None:
    """把确定性图案直接写进 BytesIO（PNG）。"""
    pixels = bytearray(width * height * 3)
    i = 0
    for y in range(height):
        for x in range(width):
            pixels[i] = (x * 7 + y * 13) & 0xFF
            pixels[i + 1] = (x * 3 + y * 5 + 40) & 0xFF
            pixels[i + 2] = ((x ^ y) * 11 + 20) & 0xFF
            i += 3
    Image.frombytes("RGB", (width, height), bytes(pixels)).save(buf, format="PNG")


# ------------------------------------------------------------ 掉线补片复用缓存
class OfflineReuseCacheTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.mkdtemp(prefix="cache-offline-")
        self.coord = start_system(self.tempdir, delay=0.6, heartbeat_timeout=10.0)

    def tearDown(self):
        self.coord.stop()

    def test_redispatch_reuses_same_cache_and_single_decode(self):
        job_dir = os.path.join(self.tempdir, "job")
        src = os.path.join(self.tempdir, "source.png")
        make_solid_image(src, 1024, 1024, (30, 90, 200))  # 4x4=16
        load_direct_job(self.coord, job_dir, src, 1024, 1024, "offline-job")
        cache = self.coord._image_cache
        self.assertIsNotNone(cache)

        wait_until(
            lambda: self.coord.workers["worker-1"].in_flight is not None,
            timeout=5, label="A 开始切割",
        )
        self.coord.set_offline("worker-1", "缓存复用测试掉线")

        wait_until(
            lambda: all(t.state == DELIVERED for t in self.coord.tiles.values()),
            timeout=30, label="掉线补片后全部交付",
        )
        self.assertGreaterEqual(self.coord.workers["worker-1"].rejected, 1)
        # 全程同一个缓存对象、解码次数始终为 1（补片不重新解码）
        self.assertIs(self.coord._image_cache, cache)
        self.assertEqual(cache.decode_count, 1)
        self.assertEqual(self.coord.snapshot()["job"]["decode_count"], 1)
        wait_until(lambda: cache.released, timeout=5, label="完成后缓存回收")


# ------------------------------------------------------------ 换图缓存回收
class JobSwitchCacheTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.mkdtemp(prefix="cache-switch-")
        self.coord = start_system(self.tempdir, delay=0.5, heartbeat_timeout=10.0)

    def tearDown(self):
        self.coord.stop()

    def test_switch_recycles_old_cache_and_old_tiles_write_old_dir(self):
        # ---- 旧任务：1024x1024 = 4x4 共 16 片，较慢 ----
        job1_dir = os.path.join(self.tempdir, "job1")
        src1 = os.path.join(self.tempdir, "source1.png")
        make_pattern_image(src1, 1024, 1024)
        load_direct_job(self.coord, job1_dir, src1, 1024, 1024, "old-job-id")
        old_cache = self.coord._image_cache
        self.assertIsNotNone(old_cache)

        wait_until(
            lambda: self.coord.workers["worker-1"].in_flight is not None,
            timeout=5, label="旧任务 A 已领出在切瓦片",
        )
        old_inflight = self.coord.workers["worker-1"].in_flight
        old_spec = self.coord.tiles[old_inflight].spec

        # ---- 换图：新任务 542x296 = 3x2 共 6 片，调快后续瓦片 ----
        self.coord.set_speed("worker-1", 0.02)
        self.coord.set_speed("worker-2", 0.02)
        job2_dir = os.path.join(self.tempdir, "job2")
        src2 = os.path.join(self.tempdir, "source2.png")
        make_solid_image(src2, 542, 296, (220, 80, 40))
        load_direct_job(self.coord, job2_dir, src2, 542, 296, "new-job-id")
        new_cache = self.coord._image_cache

        # 旧缓存立即标记退休，且是另一个对象；当前任务切换为新任务
        self.assertIsNot(old_cache, new_cache)
        self.assertTrue(old_cache.retired)
        self.assertEqual(self.coord.job_id, "new-job-id")
        self.assertEqual(self.coord.snapshot()["job"]["decode_count"], 1)
        self.assertIn("old-job-id", self.coord.archived_jobs)

        # 旧缓存等在途执行器 crop 取完像素后释放（lease  drain；
        # 注意此时 PNG 可能仍在写盘，缓存释放不以写盘完成为条件）
        wait_until(lambda: old_cache.released, timeout=8,
                   label="旧缓存在途租约归零后释放")

        # 旧任务的在途瓦片写完 PNG 后凭归档代次被验收（换图不提升代次、
        # 不重派）；deliver 在 save 完成之后，此时文件才是完整 PNG
        archived_tile = self.coord.archived_jobs["old-job-id"].tiles[old_inflight]
        wait_until(lambda: archived_tile.state == DELIVERED, timeout=8,
                   label="旧任务在途瓦片归档验收")
        old_tile_in_old_dir = archived_tile.output_path
        self.assertTrue(old_tile_in_old_dir and os.path.exists(old_tile_in_old_dir))
        self.assertTrue(
            old_tile_in_old_dir.startswith(os.path.join(job1_dir, "tiles")),
            "旧瓦片必须写入原任务目录",
        )
        with Image.open(old_tile_in_old_dir) as out:
            self.assertEqual(out.size, (old_spec.width, old_spec.height))
            old_got = out.tobytes()
        old_expected, _ = reference_crop_bytes(src1, old_spec)
        self.assertEqual(old_got, old_expected, "旧目录瓦片像素应来自旧图缓存")

        # 新任务由两台执行器直接开切并全部交付到**新任务目录**
        wait_until(
            lambda: all(t.state == DELIVERED for t in self.coord.tiles.values()),
            timeout=20, label="新任务全部交付",
        )
        snap = self.coord.snapshot()
        self.assertEqual(snap["job"]["counts"][DELIVERED], 6)
        new_tiles = os.listdir(os.path.join(job2_dir, "tiles"))
        self.assertEqual(len(new_tiles), 6)
        for tid, tile in self.coord.tiles.items():
            self.assertTrue(
                tile.output_path.startswith(os.path.join(job2_dir, "tiles")),
                f"新瓦片 {tid} 不应写到旧目录: {tile.output_path}",
            )
            with Image.open(tile.output_path) as out:
                self.assertEqual(out.size, (tile.spec.width, tile.spec.height))
                # 新图为纯色 (220,80,40)，瓦片像素必须来自新图而非旧缓存
                px = out.convert("RGB").getpixel((0, 0))
                self.assertEqual(px, (220, 80, 40))
        wait_until(lambda: new_cache.released, timeout=5,
                   label="新任务完成后缓存释放")

        # 事件日志里能看到旧缓存回收记录（页面可观测）
        self.assertTrue(
            any(
                "整图缓存已释放" in e["message"] and "old-job-id" in e["message"]
                for e in self.coord.events
            ),
            "事件日志应包含旧任务缓存释放记录",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
