"""知识库批量导入插件。

绕过网页控制端"单次最多 10 个文件"的限制，将本地目录下的文件（默认 .md）
批量导入到指定的 AstrBot 知识库。直接复用 AstrBot 内部的 KBHelper.upload_document，
与网页端走完全相同的解析、分块、向量化代码路径，仅去掉数量限制。

用法见 README.md。
"""

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Any

import aiofiles

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.star.filter.permission import PermissionType

# Windows 盘符路径，如 D:\... 或 D:/...
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")


class ImportTaskState:
    """单个后台导入任务在内存中的运行状态。"""

    def __init__(self, kb_id: str, kb_name: str, root: str, total: int, umo: str) -> None:
        self.kb_id = kb_id
        self.kb_name = kb_name
        self.root = root
        self.total = total
        self.umo = umo  # 启动任务的会话 unified_msg_origin，用于后台推送进度
        self.done = 0
        self.failed: list[dict[str, str]] = []
        self.skipped = 0
        self.current_file = ""
        self.start_ts = time.monotonic()
        self.stop_ts: float | None = None
        self.status = "running"  # running | stopped | completed | failed
        self.error: str | None = None
        self.cancel_event = asyncio.Event()

    def summary(self) -> str:
        elapsed = (self.stop_ts if self.stop_ts else time.monotonic()) - self.start_ts
        mins, secs = divmod(int(elapsed), 60)
        rate = self.done / elapsed if elapsed > 0 else 0.0
        remaining = self.total - self.done - self.skipped - len(self.failed)
        eta = remaining / rate if rate > 0 else 0.0
        eta_min, eta_sec = divmod(int(eta), 60)
        lines = [
            f"知识库: {self.kb_name}",
            f"根目录: {self.root}",
            f"状态: {self.status}",
            f"进度: {self.done} 完成 / {self.skipped} 跳过 / {len(self.failed)} 失败 / {self.total} 总计",
        ]
        if self.current_file and self.status == "running":
            lines.append(f"当前文件: {self.current_file}")
        lines.append(f"耗时: {mins}分{secs}秒")
        if rate > 0:
            lines.append(f"速率: {rate:.2f} 文件/秒")
        if self.status == "running" and rate > 0:
            lines.append(f"预计剩余: {eta_min}分{eta_sec}秒")
        if self.failed:
            shown = self.failed[:10]
            lines.append("失败列表(最多显示10条):")
            for f in shown:
                lines.append(f"  - {f['file']}: {f['error']}")
            if len(self.failed) > 10:
                lines.append(f"  ...还有 {len(self.failed) - 10} 条")
        if self.error:
            lines.append(f"任务错误: {self.error}")
        return "\n".join(lines)


@register(
    "astrbot_plugin_knowledgebase_importer",
    "stellezetex",
    "批量将本地目录下的文件导入 AstrBot 知识库，绕过网页端单次 10 个文件限制。",
    "1.0.0",
)
class KnowledgeBaseImporterPlugin(Star):
    def __init__(self, context: Context, config: Any | None = None) -> None:
        super().__init__(context)
        self.config = config
        self._cfg_chunk_size = self._get_cfg("chunk_size", 512)
        self._cfg_chunk_overlap = self._get_cfg("chunk_overlap", 50)
        self._cfg_batch_size = self._get_cfg("batch_size", 32)
        self._cfg_tasks_limit = self._get_cfg("tasks_limit", 3)
        self._cfg_max_retries = self._get_cfg("max_retries", 3)
        self._cfg_progress_interval = self._get_cfg("progress_interval", 20)
        self._cfg_glob_pattern = self._get_cfg("glob_pattern", "*.md")
        self._task: ImportTaskState | None = None
        self._bg_task: asyncio.Task | None = None

    def _get_cfg(self, key: str, default):
        if self.config is None:
            return default
        try:
            return self.config.get(key, default)
        except AttributeError:
            return default

    async def terminate(self) -> None:
        """插件卸载/重载时停止后台任务。"""
        if self._task is not None:
            self._task.cancel_event.set()
        if self._bg_task is not None and not self._bg_task.done():
            self._bg_task.cancel()
            try:
                await self._bg_task
            except (asyncio.CancelledError, Exception):
                pass

    # ===== 指令组 =====

    @filter.command_group("kbimport")
    @filter.permission_type(PermissionType.ADMIN)
    def kbimport_group(self):
        """知识库批量导入。子命令: list / start / status / stop（均需管理员权限）"""
        pass

    @kbimport_group.command("list")
    @filter.permission_type(PermissionType.ADMIN)
    async def list_kbs(self, event: AstrMessageEvent):
        """列出所有知识库及其序号，供 start 命令选择。"""
        kb_manager = self.context.kb_manager
        if kb_manager is None:
            yield event.plain_result("知识库模块未就绪。")
            return
        kbs = await kb_manager.list_kbs()
        if not kbs:
            yield event.plain_result("当前没有任何知识库，请先在网页控制端创建一个。")
            return
        lines = ["可用知识库(用 start 命令时填写序号):"]
        for idx, kb in enumerate(kbs, 1):
            lines.append(
                f"  {idx}. {kb.kb_name} | 文档数 {kb.doc_count} | 块数 {kb.chunk_count}"
            )
        lines.append("")
        lines.append("用法: /kbimport start <序号> <文件目录路径>")
        yield event.plain_result("\n".join(lines))

    @kbimport_group.command("start")
    @filter.permission_type(PermissionType.ADMIN)
    async def start_import(
        self,
        event: AstrMessageEvent,
        index: int,
        path: GreedyStr,
    ):
        """启动后台批量导入。参数: <知识库序号> <文件目录路径>"""
        kb_manager = self.context.kb_manager
        if kb_manager is None:
            yield event.plain_result("知识库模块未就绪。")
            return

        # 校验是否已有任务在跑
        if self._task is not None and self._task.status == "running":
            yield event.plain_result(
                "已有导入任务正在运行，请先 /kbimport stop 或等待完成。"
            )
            return

        # 解析知识库序号
        kbs = await kb_manager.list_kbs()
        if not kbs:
            yield event.plain_result("当前没有任何知识库，请先在网页控制端创建一个。")
            return
        if index < 1 or index > len(kbs):
            yield event.plain_result(
                f"序号无效，有效范围 1-{len(kbs)}。请用 /kbimport list 查看。"
            )
            return
        kb = kbs[index - 1]
        kb_helper = await kb_manager.get_kb(kb.kb_id)
        if kb_helper is None:
            yield event.plain_result(f"知识库 {kb.kb_name} 不可用。")
            return
        if kb_helper.init_error:
            yield event.plain_result(
                f"知识库 {kb.kb_name} 初始化失败: {kb_helper.init_error}\n请先在网页端修复后重试。"
            )
            return

        # 解析并校验路径
        root_path = self._resolve_path(str(path))
        if root_path is None:
            yield event.plain_result(
                f"路径不存在: {path}\n"
                f"已尝试原始路径与 WSL /mnt 转换。请确认路径正确。"
            )
            return
        if not root_path.is_dir():
            yield event.plain_result(f"路径不是目录: {root_path}")
            return

        # 收集待导入文件
        files = sorted(
            p for p in root_path.rglob(self._cfg_glob_pattern) if p.is_file()
        )
        if not files:
            yield event.plain_result(
                f"目录 {root_path} 下未找到匹配 {self._cfg_glob_pattern} 的文件。"
            )
            return

        # 去重: 已存在于知识库的 doc_name + KV 已完成集合
        existing = await self._load_existing_doc_names(kb_helper)
        done_key = f"kb:{kb.kb_id}:done"
        done_list = await self.get_kv_data(done_key, [])
        existing.update(done_list)
        skipped = sum(1 for f in files if self._doc_name(root_path, f) in existing)
        logger.info(
            f"[KBImporter] 知识库 {kb.kb_name} 已有 {len(existing)} 个文档，"
            f"本次将跳过 {skipped} 个，实际待传 {len(files) - skipped} 个。"
        )

        # 初始化任务状态
        self._task = ImportTaskState(
            kb_id=kb.kb_id,
            kb_name=kb.kb_name,
            root=str(root_path),
            total=len(files),
            umo=event.unified_msg_origin,
        )
        self._task.skipped = skipped

        # 启动后台任务
        self._bg_task = asyncio.create_task(
            self._run_import(kb_helper, root_path, files, existing, done_key)
        )

        yield event.plain_result(
            f"已启动后台导入任务。\n"
            f"知识库: {kb.kb_name}\n"
            f"根目录: {root_path}\n"
            f"待处理: {len(files)} 个文件(跳过已存在 {skipped} 个)\n\n"
            f"用 /kbimport status 查看进度，/kbimport stop 停止。"
        )

    @kbimport_group.command("status")
    @filter.permission_type(PermissionType.ADMIN)
    async def status(self, event: AstrMessageEvent):
        """查看当前导入任务进度。"""
        if self._task is None:
            yield event.plain_result("当前没有导入任务。用 /kbimport start 启动一个。")
            return
        yield event.plain_result(self._task.summary())

    @kbimport_group.command("stop")
    @filter.permission_type(PermissionType.ADMIN)
    async def stop(self, event: AstrMessageEvent):
        """停止当前导入任务。已上传的文件会保留，可续传。"""
        if self._task is None or self._task.status != "running":
            yield event.plain_result("当前没有正在运行的导入任务。")
            return
        self._task.cancel_event.set()
        yield event.plain_result("已请求停止任务，将在当前文件处理完后退出。")

    # ===== 后台导入逻辑 =====

    async def _run_import(
        self,
        kb_helper,
        root: Path,
        files: list[Path],
        existing: set[str],
        done_key: str,
    ) -> None:
        """后台批量上传主循环。"""
        task = self._task
        assert task is not None
        done_set: set[str] = set(existing)
        # 增量持久化缓冲: 每积累 progress_interval 个新完成就写一次 KV
        pending_persist: list[str] = []
        progress_interval = max(1, self._cfg_progress_interval)

        try:
            for file_path in files:
                if task.cancel_event.is_set():
                    task.status = "stopped"
                    task.stop_ts = time.monotonic()
                    logger.info("[KBImporter] 任务已被用户停止。")
                    await self._notify(task, "导入任务已停止。")
                    return

                doc_name = self._doc_name(root, file_path)
                task.current_file = doc_name

                # 去重: 跳过已存在
                if doc_name in done_set:
                    continue

                try:
                    async with aiofiles.open(file_path, "rb") as f:
                        content = await f.read()

                    await kb_helper.upload_document(
                        file_name=doc_name,
                        file_content=content,
                        file_type=file_path.suffix.lstrip(".").lower() or "md",
                        chunk_size=self._cfg_chunk_size,
                        chunk_overlap=self._cfg_chunk_overlap,
                        batch_size=self._cfg_batch_size,
                        tasks_limit=self._cfg_tasks_limit,
                        max_retries=self._cfg_max_retries,
                    )
                    task.done += 1
                    done_set.add(doc_name)
                    pending_persist.append(doc_name)
                except Exception as e:
                    err = str(e).strip() or type(e).__name__
                    logger.warning(
                        f"[KBImporter] 上传失败 {doc_name}: {err}", exc_info=True
                    )
                    task.failed.append({"file": doc_name, "error": err})

                # 周期性进度推送 + KV 持久化
                if task.done % progress_interval == 0 and task.done > 0:
                    if pending_persist:
                        await self.put_kv_data(done_key, list(done_set))
                        pending_persist.clear()
                    await self._notify(task, task.summary())

            # 收尾
            if pending_persist:
                await self.put_kv_data(done_key, list(done_set))
            task.status = "completed"
            task.stop_ts = time.monotonic()
            logger.info("[KBImporter] 导入任务完成。")
            await self._notify(task, "导入任务完成。\n\n" + task.summary())
        except Exception as e:
            task.status = "failed"
            task.stop_ts = time.monotonic()
            task.error = str(e)
            logger.error(f"[KBImporter] 导入任务异常终止: {e}", exc_info=True)
            await self._notify(task, "导入任务异常终止。\n\n" + task.summary())

    async def _notify(self, task: ImportTaskState, text: str) -> None:
        """向启动任务的会话推送进度消息。失败则仅记日志。"""
        try:
            chain = MessageChain().message(text)
            ok = await self.context.send_message(task.umo, chain)
            if not ok:
                logger.info(
                    f"[KBImporter] 进度推送未送达(平台未匹配，如 qq_official)，"
                    f"可用 /kbimport status 查询。"
                )
        except Exception as e:
            logger.warning(f"[KBImporter] 进度推送失败: {e}")

    # ===== 辅助方法 =====

    @staticmethod
    def _doc_name(root: Path, file_path: Path) -> str:
        """相对根目录的路径作为文档名，避免不同子目录同名冲突。"""
        try:
            rel = file_path.relative_to(root)
        except ValueError:
            rel = Path(file_path.name)
        # 统一用正斜杠，跨平台一致
        return rel.as_posix()

    async def _load_existing_doc_names(self, kb_helper) -> set[str]:
        """分页拉取知识库中已有文档的 doc_name 集合。"""
        names: set[str] = set()
        page_size = 500
        offset = 0
        while True:
            docs = await kb_helper.list_documents(offset=offset, limit=page_size)
            if not docs:
                break
            for d in docs:
                if d.doc_name:
                    names.add(d.doc_name)
            if len(docs) < page_size:
                break
            offset += page_size
        return names

    def _resolve_path(self, raw: str) -> Path | None:
        """跨平台路径解析。

        1. 原样尝试(覆盖 Linux/WSL /mnt/.../ 原生 Windows X:\\ ...)
        2. 原样不存在 + 形如 Windows 盘符 + POSIX 系统 + /mnt 存在
           -> 转成 /mnt/<小写盘符>/... 再试
        3. 都不行返回 None
        """
        raw = raw.strip().strip('"').strip("'")
        if not raw:
            return None

        # 去掉可能包裹的 file:// 前缀
        if raw.lower().startswith("file://"):
            raw = raw[7:]

        candidate = Path(raw)
        if candidate.exists():
            return candidate.resolve()

        # Windows 盘符路径在 POSIX(WSL) 下转 /mnt/<盘符>
        if os.name == "posix":
            m = _WIN_DRIVE_RE.match(raw)
            if m:
                drive = m.group(1).lower()
                rest = m.group(2).replace("\\", "/")
                converted = Path("/mnt") / drive / rest
                if converted.exists():
                    return converted.resolve()

        return None
