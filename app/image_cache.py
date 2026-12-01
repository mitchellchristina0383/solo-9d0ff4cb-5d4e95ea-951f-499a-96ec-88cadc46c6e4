"""任务级整图解码像素缓存：一次 Pillow 解码，全任务共用。

旧实现里每个瓦片都要 ``Image.open(原图) + im.load()`` 重解码一次整图，
N 张瓦片就把同一张底图完整解码 N 遍。本模块把**上传校验时的那一次**
Pillow 整图解码产物保留为一份只读的已解码像素缓存：

- 上传接口用 :meth:`PixelCache.decode` 完成格式校验 + 尺寸读取 + 整图解码，
  得到的缓存直接交给协调器；
- 两台执行器（以及掉线补片、工作偷取后的重切）都通过
  :meth:`PixelCache.crop` / :class:`CacheLease` 从同一份缓存裁切，
  不再打开或解码原图；
- 每个任务在内存中至多持有这一份整图像素缓存（协调器 ``_image_cache``
  唯一引用）；
- 每次裁切先取一个 lease（引用计数）。``Image.crop`` 会把目标区域像素
  即时复制成独立瓦片图像，因此 worker 在 crop 返回后即可释放 lease，
  随后的 PNG 写盘不再依赖整图缓存；
- 任务切完或换图时协调器调用 :meth:`PixelCache.retire`；若仍有执行器
  已领任务、正在睡眠/裁切（持有 lease），缓存会等最后一个 lease 释放后
  才 ``close()``，真正回收整图像素内存。换图瞬间旧任务已取出的瓦片仍可
  凭各自的独立像素副本写入原任务目录。

线程安全：缓存图像在解码后不再被修改，``crop`` 只读源核心并生成独立
新核心，多个执行器并发裁切 / 写 PNG 互不阻塞；lease 计数与关闭由
内部锁保护。
"""

from __future__ import annotations

import threading
from typing import Callable, Optional

from PIL import Image

from .tiler import TileSpec


class CacheLease:
    """一次（已领取任务的）裁切对整图缓存的临时引用。

    lease 由协调器在派发任务时通过 :meth:`PixelCache.acquire` 取得并随
    任务交给执行器；执行器完成 crop（像素已复制到独立瓦片）后必须
    :meth:`release`。
    """

    __slots__ = ("_cache", "_released")

    def __init__(self, cache: "PixelCache") -> None:
        self._cache = cache
        self._released = False

    def crop(self, spec: TileSpec) -> Image.Image:
        """从被引用的整图缓存裁切一张瓦片，返回独立像素图像。"""
        if self._released:
            raise RuntimeError("整图缓存 lease 已释放，不能再裁切")
        return self._cache._crop(spec)

    def release(self) -> None:
        """释放引用；若缓存已退休且引用归零，则关闭并回收像素。"""
        if self._released:
            return
        self._released = True
        self._cache._release_lease()


class PixelCache:
    """一份任务级的、已完整解码的整图像素缓存。"""

    def __init__(
        self,
        job_id: str,
        image: Image.Image,
        decode_count: int = 1,
        on_close: Optional[Callable[["PixelCache"], None]] = None,
    ) -> None:
        self.job_id = job_id
        self._image: Optional[Image.Image] = image
        self._on_close = on_close
        self._lock = threading.Lock()
        self._leases = 0
        self._retired = False
        self._closed = False

        # 本缓存代表的整图解码次数（上传校验的那一次即 1；
        # 正常流程中掉线补片/偷取/重派都复用，不会增加）。
        self.decode_count = int(decode_count)
        self.mode = image.mode
        self.width, self.height = image.size
        # 未压缩像素缓冲的大致字节数（mode 通道数 × 宽 × 高），仅用于观测。
        self.buffer_bytes = self.width * self.height * len(image.getbands())

    # ------------------------------------------------------------ 解码入口
    @classmethod
    def decode(
        cls,
        image_path: str,
        job_id: str = "",
        decode_count: int = 1,
        on_close: Optional[Callable[["PixelCache"], None]] = None,
    ) -> "PixelCache":
        """打开图片并完整解码整图恰好一次，返回共享缓存。

        ``Image.open`` 是懒解码，这里显式 ``load()`` 完成整图解码（同时
        完成可解析性校验）；再 ``copy()`` 出一份拥有独立核心缓冲的图像，
        使缓存生命周期脱离文件句柄与 ``with`` 上下文。损坏文件会抛出
        Pillow 异常，由调用方转换为 HTTP 400。
        """
        with Image.open(image_path) as im:
            im.load()
            pixels = im.copy()
        return cls(
            job_id=job_id,
            image=pixels,
            decode_count=decode_count,
            on_close=on_close,
        )

    # ------------------------------------------------------------ 引用计数
    def acquire(self) -> CacheLease:
        """领取一个裁切引用（协调器派发任务时调用，调用方持协调器锁）。"""
        with self._lock:
            if self._closed or self._image is None:
                raise RuntimeError(f"整图缓存 {self.job_id} 已释放，不能再派发裁切")
            self._leases += 1
            return CacheLease(self)

    def crop(self, spec: TileSpec) -> Image.Image:
        """便捷裁切：自取 lease、裁切、取完像素立即释放。"""
        lease = self.acquire()
        try:
            return self._crop(spec)
        finally:
            lease.release()

    def _crop(self, spec: TileSpec) -> Image.Image:
        image = self._image
        if image is None:
            raise RuntimeError(f"整图缓存 {self.job_id} 已关闭")
        box = (spec.left, spec.upper, spec.right, spec.lower)
        # Pillow >= 3.4 的 crop 为即时复制区域像素，返回图像与源缓存不
        # 共享像素缓冲；源缓存全程只读，多线程并发裁切安全。
        return image.crop(box)

    def _release_lease(self) -> None:
        with self._lock:
            self._leases = max(0, self._leases - 1)
            should_close = self._retired and self._leases == 0
        if should_close:
            self.close()

    # ------------------------------------------------------------ 生命周期
    def retire(self) -> None:
        """标记缓存不再服务新任务；在途 lease 取完像素后自动关闭。"""
        with self._lock:
            self._retired = True
            should_close = self._leases == 0
        if should_close:
            self.close()

    def close(self) -> None:
        """立即关闭底层 PIL 图像并释放整图像素（幂等）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            image = self._image
            self._image = None
        if image is not None:
            try:
                image.close()
            except Exception:  # pragma: no cover - 关闭失败不影响流程
                pass
        if self._on_close is not None:
            try:
                self._on_close(self)
            except Exception:  # pragma: no cover - 观测回调不得影响回收
                pass

    # ------------------------------------------------------------ 观测
    @property
    def active_leases(self) -> int:
        with self._lock:
            return self._leases

    @property
    def retired(self) -> bool:
        with self._lock:
            return self._retired

    @property
    def released(self) -> bool:
        with self._lock:
            return self._closed

    def stats(self) -> dict:
        with self._lock:
            return {
                "job_id": self.job_id,
                "mode": self.mode,
                "width": self.width,
                "height": self.height,
                "buffer_bytes": self.buffer_bytes,
                "decode_count": self.decode_count,
                "active_leases": self._leases,
                "retired": self._retired,
                "released": self._closed,
            }
