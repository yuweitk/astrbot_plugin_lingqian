"""灵签抽签插件。

数据以 https://www.ttlingqian.com/ 为主来源，并用 https://www.linglingqian.com/
和 https://m.junzige.cn/lingqian/ 对照补缺，全部统一为简体中文：
- 37 个常规灵签系列，共 2616 签（相同签文的寺庙签种已合并为别名，含黄大仙第 100 签补自 linglingqian、月老签王）；
- 文王神卦 64 个问事项目 × 8 爻 = 512 条卦辞（站点标注 888 为最大卦号）；
- 已排除已有的浅草寺抽签、金钱卦、诸葛神算。
支持标准 command 指令、内联键盘按钮和按钮回调。
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .buttons import (
    is_own_button,
    supports_keyboard,
    resolve_wake_prefix,
    send_with_buttons,
)

PLUGIN_DIR = Path(__file__).parent
DATA_FILE = PLUGIN_DIR / "lingqian_data.json"

DEFAULT_PAGE_CHARS = 900
MAX_PAGES = 20
MAX_LAST_USERS = 2000

# 文王神卦：随机数取余 -> 八卦方位 -> 卦号，逻辑与来源站 wenwang.js 完全一致。
WENWANG_SWC = {1: 0, 6: 1, 7: 2, 4: 3, 5: 4, 3: 5, 8: 6, 2: 7}
WENWANG_SW = {0: 1, 1: 6, 2: 7, 3: 4, 4: 5, 5: 3, 6: 8, 7: 2}

DEFAULT_BUTTONS = [
    {
        "__template_key": "button",
        "id": "again",
        "label": "再抽",
        "action": "command",
        "value": "灵签",
        "style": "primary",
        "row": 0,
    },
    {
        "__template_key": "button",
        "id": "menu",
        "label": "签种",
        "action": "command",
        "value": "灵签列表",
        "style": "success",
        "row": 0,
    },
    {
        "__template_key": "button",
        "id": "yuelao",
        "label": "月老",
        "action": "command",
        "value": "灵签 月老灵签",
        "style": "primary",
        "row": 1,
    },
    {
        "__template_key": "button",
        "id": "caishen",
        "label": "财神",
        "action": "command",
        "value": "灵签 财神灵签",
        "style": "default",
        "row": 1,
    },
    {
        "__template_key": "button",
        "id": "guandi",
        "label": "关帝",
        "action": "command",
        "value": "灵签 关帝灵签",
        "style": "default",
        "row": 1,
    },
    {
        "__template_key": "button",
        "id": "guanyin",
        "label": "观音",
        "action": "command",
        "value": "灵签 观音灵签",
        "style": "default",
        "row": 1,
    },
]

SEP = "━━━━━━━━━━━━━━"


def wenwang_recno(wz: int, bw: int) -> int:
    """按站点的推演规则，由问事项目码和随机数余数算出卦号。"""
    swc = wz // 10
    gwc = wz - swc * 10
    swz = (WENWANG_SWC.get(swc, 7) + bw - 1) % 8
    gwz = (WENWANG_SWC.get(gwc, 7) + bw - 1) % 8
    return bw * 100 + WENWANG_SW[swz] * 10 + WENWANG_SW[gwz]


@register(
    "astrbot_plugin_lingqian",
    "雨爲",
    "天天灵签：观音/月老/关帝/文王神卦等 18 种灵签，支持按钮交互",
    "v1.0.0",
)
class LingqianPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self.categories: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._aliases: list[tuple[str, dict[str, Any]]] = []
        self._last: dict[tuple[str, str], str] = {}
        self._load_data()

    # ---------- 数据加载 ----------

    def _load_data(self) -> None:
        if not DATA_FILE.is_file():
            logger.error(f"[灵签] 数据文件缺失：{DATA_FILE}")
            return
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                payload = json.load(f)
            self.categories = payload.get("categories", [])
        except Exception as exc:
            logger.error(f"[灵签] 数据读取失败：{exc}")
            return

        alias_pairs: list[tuple[str, dict[str, Any]]] = []
        for cat in self.categories:
            cid = str(cat.get("id") or "")
            self._by_id[cid] = cat
            for alias in cat.get("aliases") or []:
                alias = str(alias).strip()
                if alias:
                    alias_pairs.append((alias, cat))
        # 长别名优先，避免「月老」抢先匹配「月老灵签」。
        alias_pairs.sort(key=lambda item: len(item[0]), reverse=True)
        self._aliases = alias_pairs
        total_signs = sum(
            c.get("count", 0) for c in self.categories if not c.get("is_special")
        )
        logger.info(
            f"[灵签] 已加载 {len(self.categories)} 种灵签，"
            f"常规灵签 {total_signs} 支"
        )

    # ---------- 小工具 ----------

    def _page_chars(self) -> int:
        try:
            value = int(self.config.get("page_chars", DEFAULT_PAGE_CHARS))
            return max(300, min(1500, value))
        except (TypeError, ValueError):
            return DEFAULT_PAGE_CHARS

    @staticmethod
    def _user_key(event: AstrMessageEvent) -> tuple[str, str]:
        try:
            origin = str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:
            origin = ""
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:
            sender = ""
        return origin, sender

    def _remember(self, event: AstrMessageEvent, cid: str) -> None:
        if len(self._last) >= MAX_LAST_USERS:
            self._last.clear()
        self._last[self._user_key(event)] = cid

    def _remembered(self, event: AstrMessageEvent) -> str | None:
        return self._last.get(self._user_key(event))

    def _default_category(self) -> dict[str, Any] | None:
        prefer = str(self.config.get("default_category") or "guanyin").strip()
        if prefer in self._by_id:
            return self._by_id[prefer]
        return self.categories[0] if self.categories else None

    @staticmethod
    def _extract_arg(event: AstrMessageEvent, text: str) -> str:
        text = (text or "").strip()
        raw = (getattr(event, "message_str", "") or "").strip()
        parts = raw.split(maxsplit=1)
        if len(parts) == 2:
            candidate = parts[1].strip()
            if not text or candidate.startswith(text):
                text = candidate
        return text.strip()

    @staticmethod
    def _paginate(text: str, limit: int) -> list[str]:
        lines = str(text or "").split("\n")
        pages: list[str] = []
        cur: list[str] = []
        cur_len = 0
        for line in lines:
            while len(line) > limit:
                if cur:
                    pages.append("\n".join(cur))
                    cur, cur_len = [], 0
                pages.append(line[:limit])
                line = line[limit:]
                if len(pages) >= MAX_PAGES:
                    return pages
            if cur and cur_len + len(line) + 1 > limit:
                pages.append("\n".join(cur))
                cur, cur_len = [], 0
            cur.append(line)
            cur_len += len(line) + 1
            if len(pages) >= MAX_PAGES:
                break
        if cur and len(pages) < MAX_PAGES:
            pages.append("\n".join(cur))
        return pages or [""]

    # ---------- 菜单与按钮 ----------

    SHORT_LABELS = {
        "guanyin": "观音", "yuelao": "月老", "guandi": "关帝", "caishen": "财神",
        "lvzu": "吕祖", "huangdaxian": "黄大仙", "fozu": "佛祖", "mazu": "妈祖",
        "wenchang": "文昌", "kongzi": "孔子", "daojiao": "道教", "zhangtianshi": "天师",
        "chenghuang": "城隍", "tianhou": "天后", "xysyy": "姻缘", "qsy": "清水",
        "dongyue": "东岳", "nvwa": "女娲", "wudang": "真武", "szs": "九仙",
        "lxy": "龙须", "spzsg": "三平", "ssgw": "三山", "tdg": "土地",
        "wenshupusa": "文殊", "jigong": "济公", "chegong": "车公",
        "dizangwang": "地藏", "yijing": "易经", "taishanglaojun": "老君",
        "wenwang": "文王", "tianxiadiyiqian": "第一", "qitiandasheng": "大圣",
        "zhougong": "周公", "yudi": "玉帝", "wanggong": "王公",
        "beidi": "北帝", "bsdadi": "保生"
    }

    MENU_PRIORITY = [
        "guanyin", "yuelao", "guandi", "caishen", "lvzu",
        "huangdaxian", "fozu", "mazu", "wenchang", "kongzi",
        "daojiao", "zhangtianshi", "chenghuang", "tianhou", "xysyy",
        "qsy", "dongyue", "nvwa", "wudang", "szs",
    ]
    MENU_PAGE_SIZE = 20

    def _ordered_categories(self) -> list[dict[str, Any]]:
        ordered: list[dict[str, Any]] = []
        seen: set[str] = set()
        for cid in self.MENU_PRIORITY:
            cat = self._by_id.get(cid)
            if cat and cid not in seen:
                ordered.append(cat)
                seen.add(cid)
        for cat in self.categories:
            cid = str(cat.get("id") or "")
            if cid not in seen:
                ordered.append(cat)
                seen.add(cid)
        return ordered

    def _short_label(self, cat: dict[str, Any]) -> str:
        cid = str(cat.get("id") or "")
        label = self.SHORT_LABELS.get(cid)
        if not label:
            label = str(cat.get("name") or "").replace("灵签", "").replace("签数", "")[:3] or "灵签"
        return label[:3]

    def _menu_page_count(self) -> int:
        cats = self._ordered_categories()
        return max(1, (len(cats) + self.MENU_PAGE_SIZE - 1) // self.MENU_PAGE_SIZE)

    def _menu_buttons(self, page: int = 0) -> list[dict[str, Any]]:
        cats = self._ordered_categories()
        total = self._menu_page_count()
        page = max(0, min(page, total - 1))
        chunk = cats[page * self.MENU_PAGE_SIZE:(page + 1) * self.MENU_PAGE_SIZE]
        items: list[tuple[str, str, str, str]] = []
        for cat in chunk:
            cid = str(cat.get("id") or "")
            items.append((f"cat_{cid}", self._short_label(cat), f"灵签 {cat.get('name')}", "primary"))
        if page > 0:
            items.append(("prev", "上页", f"灵签列表 {page}", "success"))
        if page < total - 1:
            items.append(("more", "更多", f"灵签列表 {page + 2}", "success"))
        items.append(("random", "随机", "灵签 随机", "success"))
        items.append(("help", "帮助", "灵签 帮助", "success"))
        buttons: list[dict[str, Any]] = []
        nav_row = (len(chunk) + 4) // 5
        for idx, (bid, label, value, style) in enumerate(items):
            row = idx // 5 if idx < len(chunk) else nav_row + (idx - len(chunk)) // 5
            buttons.append({
                "__template_key": "button",
                "id": bid,
                "label": label[:3],
                "action": "command",
                "value": value,
                "style": style,
                "row": row,
            })
        return buttons

    def _menu_text(self, page: int = 0) -> str:
        cats = self._ordered_categories()
        total = self._menu_page_count()
        page = max(0, min(page, total - 1))
        title = "🎋 天天灵签 · 签种列表"
        if total > 1:
            title += f"（{page + 1}/{total}）"
        lines = [title, ""]
        if page == 0:
            lines.append("发送「灵签 签种」抽签，不写签种默认沿用上次或观音")
            lines.append("指定签号：灵签 观音 25　｜　随机一签：灵签 随机")
            lines.append("文王神卦：灵签 文王 婚姻 / 灵签 文王 列表")
        else:
            lines.append("以下是其余签种，点击按钮直接抽签")
        lines.append(SEP)
        start = page * self.MENU_PAGE_SIZE
        chunk = cats[start:start + self.MENU_PAGE_SIZE]
        for idx, cat in enumerate(chunk, start + 1):
            count = int(cat.get("count") or 0)
            unit = "卦" if cat.get("is_special") else "签"
            lines.append(f"{idx}. {cat.get('name')}（{count}{unit}）")
        if page < total - 1:
            lines.append("")
            lines.append("其余签种请点下方「更多」按钮")
        return "\n".join(lines)

    async def _show_menu(self, event: AstrMessageEvent, page: int = 0):
        total = self._menu_page_count()
        page = max(0, min(page, total - 1))
        buttons = self._menu_buttons(page)
        await self._emit(event, self._menu_text(page), buttons=buttons, fallback=buttons)

    ICONS = {
        "签诗": "📜", "诗曰": "📜", "签诗：": "📜", "宫位": "🧭", "诗意": "💡",
        "解曰": "📖", "本签精髓": "✨", "解释一": "📝", "解释二": "📝",
        "典故": "📚", "分项运势": "🔮", "圣意": "🎯", "东坡解": "🖋️",
        "碧仙注": "🖋️", "解签": "🔍", "释义": "🔍", "签语": "🗣️",
        "故事": "📚", "仙机": "🧿", "签名": "🏷️", "白话": "🗨️",
        "白话解释": "🗨️", "白话浅释": "🗨️", "注": "📌", "问事": "❓",
        "感应数": "🔢", "释解": "🔍", "诗解": "📜",
    }

    @classmethod
    def _to_markdown(cls, text: str) -> str:
        """把整条签文整理成层次分明的 Markdown。"""
        blocks: list[str] = []
        section = ""
        buf: list[str] = []

        def flush() -> None:
            nonlocal buf
            if not buf:
                return
            if section in ("签诗", "诗曰"):
                lines = [f"> {x}  " for x in buf]
                blocks.append("\n".join(lines))
            elif section == "分项运势":
                items = []
                for x in buf:
                    if "：" in x:
                        k, v = x.split("：", 1)
                        items.append(f"- **{k}**：{v}")
                    else:
                        items.append(f"- {x}")
                blocks.append("\n".join(items))
            elif section == "本签精髓":
                blocks.append("\n".join(f"- {x}" for x in buf))
            elif any(re.match(r"^\d+\.\s", x) for x in buf):
                blocks.append("\n".join(f"{x}  " for x in buf))
            else:
                blocks.append("\n\n".join(buf))
            buf = []

        for raw in str(text or "").split("\n"):
            line = raw.strip()
            if not line or line.startswith("━━"):
                continue
            if line.startswith("🎋"):
                flush()
                blocks.append(f"## {line}")
                continue
            m = re.match(r"^【([^】]+)】(.*)$", line)
            if m:
                flush()
                label, rest = m.group(1).strip(), m.group(2).strip()
                base = label.rstrip("：:")
                icon = cls.ICONS.get(label) or cls.ICONS.get(base) or "▍"
                section = base
                if rest:
                    blocks.append(f"### {icon} {base}：{rest}")
                else:
                    blocks.append(f"### {icon} {base}")
                continue
            buf.append(line)
        flush()
        # 标题与正文之间加分隔线，各内容块之间空一行
        result: list[str] = []
        for i, b in enumerate(blocks):
            if i:
                if b.startswith("## "):
                    result.append("")
                else:
                    result.append("")
            result.append(b)
        md = "\n\n".join(blocks)
        md = re.sub(r"\n{3,}", "\n\n", md)
        return md.strip()

    async def _emit(
        self,
        event: AstrMessageEvent,
        text: str,
        *,
        buttons: Any = None,
        fallback: Any = None,
    ):
        """整条签文一次性发送，不分页；按钮挂在同一条消息上。"""
        raw_buttons = buttons if buttons is not None else self.config.get("buttons")
        plain_text = text
        send_text = self._to_markdown(text) if supports_keyboard(event) else plain_text
        sent = False
        try:
            sent = await send_with_buttons(
                event,
                send_text,
                raw_buttons,
                callback_prefix="lingqian",
                fallback=fallback or DEFAULT_BUTTONS,
                log=logger.warning,
                wake_prefix=resolve_wake_prefix(self.context, event),
            )
        except Exception as exc:
            logger.warning(f"[灵签] 带按钮发送失败，回退纯文本：{exc}")
            sent = False
        if not sent:
            await event.send(event.plain_result(plain_text))

    # ---------- 指令处理 ----------

    def _match_category(self, text: str) -> tuple[dict[str, Any] | None, str]:
        for alias, cat in self._aliases:
            if text == alias:
                return cat, ""
            if text.startswith(alias):
                return cat, text[len(alias):].strip()
        return None, ""

    async def _handle_text(self, event: AstrMessageEvent, text: str):
        text = (text or "").strip()
        # 兼容按钮回调 / 直接传入「灵签 观音」这类完整指令文本。
        if text.startswith("灵签"):
            text = text[2:].strip()
        if not text:
            cid = self._remembered(event)
            cat = self._by_id.get(cid or "") or self._default_category()
            if not cat:
                yield event.plain_result("灵签数据未加载，请联系管理员检查插件数据文件")
                return
            await self._draw(event, cat, "")
            return

        if text in ("列表", "菜单", "签种", "签种列表", "帮助", "help", "?", "？"):
            await self._show_menu(event, 0)
            return
        if text in ("更多", "更多灵签", "更多签种", "下一页"):
            await self._show_menu(event, 1)
            return
        pm = re.match(r"^(?:列表|签种列表|签种)\s*(\d+)$", text)
        if pm:
            await self._show_menu(event, max(0, int(pm.group(1)) - 1))
            return

        if text in ("随机", "随机一签", "随便"):
            cat = random.choice(self.categories) if self.categories else None
            if not cat:
                yield event.plain_result("灵签数据未加载，请联系管理员检查插件数据文件")
                return
            await self._draw(event, cat, "")
            return

        cat, rest = self._match_category(text)
        if cat is not None:
            await self._draw(event, cat, rest)
            return

        if text.isdigit():
            cid = self._remembered(event)
            cat = self._by_id.get(cid or "") or self._default_category()
            if cat:
                await self._draw(event, cat, text)
                return

        yield event.plain_result(
            "没找到这个签种～\n"
            "发送「灵签列表」查看全部 18 种灵签。\n"
            "例如：灵签 观音　灵签 月老 25　灵签 文王 婚姻　灵签 随机"
        )

    async def _draw(self, event: AstrMessageEvent, cat: dict[str, Any], rest: str):
        if cat.get("is_special"):
            await self._draw_wenwang(event, cat, rest)
        else:
            await self._draw_sign(event, cat, rest)

    async def _draw_sign(self, event: AstrMessageEvent, cat: dict[str, Any], rest: str):
        signs = cat.get("signs") or []
        if not signs:
            await event.send(event.plain_result(f"{cat.get('name')} 暂无可用签文"))
            return

        question = ""
        sign: dict[str, Any] | None = None
        if rest.isdigit():
            no = int(rest)
            sign = next((s for s in signs if int(s.get("no", 0)) == no), None)
            if sign is None:
                await event.send(event.plain_result(
                    f"{cat.get('name')} 的签号范围是 1-{len(signs)}，没有第 {no} 签。"
                ))
                return
        else:
            if rest:
                question = rest
            sign = random.choice(signs)

        self._remember(event, str(cat.get("id") or ""))
        head = f"🎋 {cat.get('name')} · 第{sign.get('no')}签"
        blocks = [head]
        if question:
            blocks.append(f"【问事】{question}")
        blocks.append(SEP)
        body = (sign.get("text") or "").strip() or "（来源页面该签暂无签文）"
        blocks.append(body)
        await self._emit(event, "\n".join(blocks))

    async def _draw_wenwang(
        self, event: AstrMessageEvent, cat: dict[str, Any], rest: str
    ):
        projects = cat.get("projects") or []
        if not projects:
            await event.send(event.plain_result("文王神卦数据缺失"))
            return

        if rest in ("列表", "项目", "问事", "问事项目"):
            self._remember(event, str(cat.get("id") or ""))
            labels = "、".join(p.get("label", "") for p in projects)
            text = (
                "🎋 文王神卦 · 问事项目（64 项）\n"
                f"{SEP}\n"
                f"{labels}\n\n"
                "用法：灵签 文王 项目名 [数字]\n"
                "例如：灵签 文王 婚姻　灵签 文王 求财 88"
            )
            await self._emit(event, text)
            return

        project: dict[str, Any] | None = None
        number: int | None = None
        rest = (rest or "").strip()
        if rest:
            if rest.isdigit():
                number = int(rest) % 1000
                project = random.choice(projects)
            else:
                for item in projects:
                    label = str(item.get("label") or "")
                    if label and label in rest:
                        project = item
                        tail = rest[rest.find(label) + len(label):]
                        m = re.search(r"\d+", tail)
                        if m:
                            number = int(m.group(0)) % 1000
                        break
                if project is None:
                    project = random.choice(projects)
        else:
            project = random.choice(projects)

        rows = project.get("rows") or []
        if not rows:
            await event.send(event.plain_result("文王神卦该项目暂无卦辞"))
            return

        if number is not None:
            bw = number % 8 or 8
            row = rows[bw - 1]
        else:
            row = random.choice(rows)

        self._remember(event, str(cat.get("id") or ""))
        blocks = [
            f"🎋 文王神卦 · 第{row.get('no')}卦",
            f"【问事】{project.get('label')}",
        ]
        if number is not None:
            blocks.append(f"【感应数】{number}")
        blocks.append(SEP)
        blocks.append(str(row.get("text") or "").strip() or "（该卦暂无卦辞）")
        await self._emit(event, "\n".join(blocks))

    # ---------- 指令入口 ----------

    @filter.command("灵签")
    async def lingqian(self, event: AstrMessageEvent, text: str = ""):
        """灵签抽签：灵签 [签种] [签号或项目]"""
        event.stop_event()
        text = self._extract_arg(event, text)
        try:
            async for item in self._handle_text(event, text):
                yield item
        except Exception as exc:
            logger.error(f"[灵签] 抽签失败：{exc}")
            yield event.plain_result(f"抽签失败：{exc}")

    @filter.command("灵签列表")
    async def lingqian_list(self, event: AstrMessageEvent, text: str = ""):
        """列出全部灵签签种（可带页码：灵签列表 2）。"""
        event.stop_event()
        arg = self._extract_arg(event, text)
        m = re.search(r"(\d+)", arg)
        page = max(0, int(m.group(1)) - 1) if m else 0
        try:
            await self._show_menu(event, page)
        except Exception as exc:
            logger.error(f"[灵签] 列表失败：{exc}")
            yield event.plain_result(f"获取列表失败：{exc}")

    @filter.command("签种列表")
    async def lingqian_list_alias(self, event: AstrMessageEvent, text: str = ""):
        """签种列表（灵签列表的别名指令）。"""
        event.stop_event()
        arg = self._extract_arg(event, text)
        m = re.search(r"(\d+)", arg)
        page = max(0, int(m.group(1)) - 1) if m else 0
        try:
            await self._show_menu(event, page)
        except Exception as exc:
            logger.error(f"[灵签] 列表失败：{exc}")
            yield event.plain_result(f"获取列表失败：{exc}")

    # ---------- 按钮回调 ----------

    @filter.button_action()
    async def on_button(self, event: AstrMessageEvent):
        """处理本插件按钮回调（callback 动作）。"""
        interaction = event.get_button_interaction()
        if interaction is None:
            return
        if not is_own_button(interaction.action_id, "lingqian"):
            return
        event.stop_event()
        data = interaction.data or {}
        raw = str(data.get("c") or "").strip()
        if not raw:
            return
        try:
            if raw in ("menu", "列表", "灵签列表"):
                await self._show_menu(event, 0)
                return
            if raw.startswith("menu:"):
                try:
                    await self._show_menu(event, max(0, int(raw.split(":", 1)[1]) - 1))
                except ValueError:
                    await self._show_menu(event, 0)
                return
            if raw.startswith(("draw:", "again:")):
                cid = raw.split(":", 1)[1].strip()
                if cid in ("menu", "列表"):
                    await self._show_menu(event)
                else:
                    async for item in self._handle_text(event, cid):
                        yield item
                return
            async for item in self._handle_text(event, raw):
                yield item
        except Exception as exc:
            logger.error(f"[灵签] 按钮处理失败：{exc}")
            yield event.plain_result(f"执行失败：{exc}")

    async def terminate(self):
        logger.info("[灵签] 插件已停止")
