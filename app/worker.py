"""本地模拟执行器：每个执行器一个常驻线程。

执行器循环：
  向协调器领任务（得到 TaskAssignment：瓦片规格 + 原任务目录 + 整图缓存 lease）
  -> 按当前速度睡眠（模拟处理耗时，可被调速/唤醒打断）
  -> 从**任务级共享整图缓存**裁切出独立瓦片像素（不再重解码原图）
  -> 释放缓存 lease（像素已取出，缓存可在换图/切完后回收）
  -> 用 Pillow 把瓦片写成 PNG（写盘期间不持有缓存引用、不占协调器锁，
     另一台执行器可同时裁片并交付）
  -> 回交协调器验收。

掉线语义：
  - 被标记 OFFLINE 后不再领取新任务，心跳停止（协调器看门狗也会判其离线）；
  - 若掉线瞬间手中有正在切割的瓦片，仍会把它切完并尝试交付，
    由协调器按"任务代次"拒收，从而真实演示迟到结果拒收；
  - 掉线补片由另一台执行器从同一份整图缓存裁切，不产生第二次整图解码。

换图语义：
  - 任务在派发时绑定 ``job_dir`` 与旧缓存 lease；换图后空闲执行器直接
    领新任务切新图，已领出的旧瓦片仍写入原任务目录，旧缓存等其 crop
    取完像素后释放。
"""

from __future__ import annotations

import os
import threading
from typing import Optional

from .coordinator import Coordinator, TaskAssignment


class SimulatedWorker(threading.Thread):
    def __init__(self, worker_id: str, coordinator: Coordinator):
        super().__init__(name=f"worker-{worker_id}", daemon=True)
        self.worker_id = worker_id
        self.coord = coordinator

    def _interruptible_sleep(self) -> bool:
        """按当前速度睡眠；返回 False 表示线程应退出。

        以 50ms 为粒度轮询，调速 / 唤醒 / 停止均可快速生效，
        睡眠开始后调整速度只影响后续瓦片，避免单瓦片被重复计时。
        """
        w = self.coord.workers[self.worker_id]
        remaining = float(w.delay_seconds)
        while remaining > 0:
            step = min(0.05, remaining)
            if w.stop_event.wait(timeout=step):
                return False
            remaining -= step
        return True

    def run(self) -> None:
        coord = self.coord
        worker_id = self.worker_id
        idle_reported = False

        while True:
            w = coord.workers[worker_id]
            if w.stop_event.is_set():
                return

            task: Optional[TaskAssignment] = coord.next_task(worker_id)
            if task is None:
                # 无活可做：等待唤醒（新任务 / 被偷后重新分配 / 恢复在线）
                if not idle_reported:
                    with coord._lock:
                        coord._log(f"{w.name} 空闲，等待任务")
                    idle_reported = True
                if w.wake_event.wait(timeout=0.25):
                    w.wake_event.clear()
                if w.stop_event.is_set():
                    return
                continue
            idle_reported = False

            tile_id = task.tile_id
            generation = task.generation
            spec = task.spec
            job_id = task.job_id
            # 输出目录在派发时刻绑定：换图后旧瓦片仍写回原任务目录。
            output_path = os.path.join(task.job_dir, "tiles", spec.filename)
            lease = task.lease

            with coord._lock:
                current = coord.workers[worker_id]
                offline_now = current.state == "OFFLINE"

            if offline_now:
                # 离线瞬间领出的任务不应发生（掉线时队列已回收），
                # 兜底：释放缓存引用后停手，由重派流程接管。
                lease.release()
                continue

            # 心跳 + 模拟处理耗时
            coord.heartbeat(worker_id)
            if not self._interruptible_sleep():
                lease.release()
                return

            tile_image = None
            try:
                # 从共享整图缓存裁切：crop 即时复制目标区域像素，
                # 返回的 tile_image 与整图缓存互不共享缓冲。
                try:
                    tile_image = lease.crop(spec)
                finally:
                    # 像素已经取到独立瓦片里，立即归还缓存引用；
                    # 若缓存已随换图/完成退休，此刻引用归零即释放整图。
                    lease.release()

                os.makedirs(os.path.dirname(output_path), exist_ok=True)
                # PNG 写盘（压缩 + I/O）期间不持有整图缓存与协调器锁，
                # 另一台执行器可以并发裁片、写盘、交付。
                tile_image.save(output_path, format="PNG")
            except Exception as exc:  # pragma: no cover - 防御路径
                lease.release()  # 幂等；crop 成功路径已释放
                coord.task_failed(
                    worker_id, tile_id, generation, str(exc), job_id=job_id
                )
                continue
            finally:
                if tile_image is not None:
                    try:
                        tile_image.close()
                    except Exception:
                        pass

            accepted, reason = coord.deliver(
                worker_id,
                tile_id,
                generation,
                output_path,
                job_id=job_id,
            )
            if not accepted:
                # 拒收说明协调器已把瓦片重派（或属于已归档旧任务的迟到
                # 结果）；删除本机这份迟到产物，避免混淆。
                # 注意：换图后代次仍匹配的旧任务交付会被验收通过、保留文件。
                try:
                    if os.path.exists(output_path):
                        os.remove(output_path)
                except OSError:
                    pass
                # 离线执行器交付被拒后进入空转，等待恢复在线
                with coord._lock:
                    if coord.workers[worker_id].state == "OFFLINE":
                        coord.workers[worker_id].in_flight = None
