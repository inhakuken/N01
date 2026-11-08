"""config.py — 配置解析。

密钥只有一处：config.json 的 `api_key`。
网页里的「初始化」和「接口设置」写的就是它。

密钥永远不打印、不写日志。第一次运行会自动生成 config.json。
"""

from __future__ import annotations

import json
from pathlib import Path

DEFAULTS = {
    "uid": "00",
    "api_key": "",
    "base_url": "https://api.deepseek.com",
    "model": "deepseek-chat",
    # 多模型：优先的排前面就用它；它没返回就自动换下一个。
    # 每项：id / label / base_url / model / api_key（留空＝用上面的 api_key）/ enabled
    "models": [
        {"id": "deepseek", "label": "DeepSeek", "enabled": True,
         "base_url": "https://api.deepseek.com", "model": "deepseek-chat",
         "api_key": ""},
    ],
    "model_prefer": "deepseek",

    # 语音：她自己决定要不要用声音说话（正文里写 [语音]）
    # 本地 Qwen3-TTS（tts/qwen3）；没有云端兜底
    # 画画（文生图，走百炼通义万相；key 默认跟 omni 共用一个）
    "draw_enabled": False,
    "draw_model": "doubao-seedream-5-0-flash-260915",
    "draw_size": "2048x2048",        # Seedream 有像素下限，2K 起
    "draw_prefix": ("一张米白色纸，淡横格线，纸角微卷。二次元可爱画风，圆脸大眼睛，胖乎乎的小手，"
                    "简笔线稿，彩色铅笔上色，颜色只有三四样，涂得淡而不匀，会涂出线外，"
                    "线条发抖有描改痕迹。画面里没有任何文字，没有对话框，没有标签。"),
    "draw_negative": ("文字，字迹，标题，字幕，印章，装饰性图标，边框，闹钟，"
                      "专业插画，精致勾线，渐变，厚涂，打光，3D渲染，照片，矢量图，"
                      "完美的对称，黑白单色，纯钢笔墨水，成品感"),
    "draw_api_key": "",
    "tts_enabled": False,
    "tts_provider": "qwen3",
        "tts_ref_audio": "",
    "tts_ref_text": "",
    "tts_language": "Chinese",
    "tts_speed": 1.0,
    "tts_max_chars": 120,
    # 本地 GPT-SoVITS 装在哪：
    "tts_qwen_home": "tts/qwen3",
    "tts_qwen_model": "checkpoints/qwen3tts-1.7b-base",
    "tts_qwen_url": "http://127.0.0.1:9881",
    "tts_autostart": True,
    "tts_qwen_port": 9881,
    
    "creator_uid": "00",
    "persona_path": r"人格本体.md",
    "persona_fallback": "persona.md",
    # 所有写死的提示词都住在这个文件夹，底下按用途分：
    #   对话本体/  主对话共享上下文：人设、规则、媒体提示、工具说明
    #   独立打分/  打分.md —— 独立请求
    #   独立媒体/  图片/视频/音频转述.md —— Omni 的独立请求
    #   空闲/      空闲.md —— 空闲时间
    "prompt_dir": "系统提示词",
    "temperature": 1.0,
    "max_tokens": 800,
    "prefix_user": True,

    # 上下文（0 表示不限）
    "history_window": 20,
    "history_mode": "append",
    # 历史里最近几轮媒体重新发原图；更早的仍用文字描述。
    # history_media_limit：< 0 表示不限，0 表示历史只发描述（旧行为）。
    # history_media_images：每轮最多几张，< 0 表示不限，0 表示这一轮不带图。
    "history_media_limit": 4,
    "history_media_images": -1,
    # 历史图片的总预算（按 data URL 字符数算）。超过就从最旧的开始不发原图，
    # 只留文字描述；防止 50MB 级请求被网关 413。-1 表示不限。
    "history_media_bytes": 30 * 1024 * 1024,
    "context_blocks": True,
    "ctx_days": 3,
    # 旧事快照按年龄分桶。每桶：年龄区间（天，半开）+ 名额。
    # 桶内**只看 B**（activation：幂律衰减 + 每次想起），名额之外不进提示词。
    # 名额是给「四十年」留的：B 决定谁进，名额决定最多进几个。
    # 0 表示不限；标签会原样出现在她的提示词里。
    "ctx_bands": [
        {"label": "最近一周", "from": 0, "to": 7, "cap": 300},
        {"label": "一周到一个月", "from": 7, "to": 30, "cap": 100},
        {"label": "一个月到一年", "from": 30, "to": 365, "cap": 80},
        {"label": "一到五年", "from": 365, "to": 1825, "cap": 30},
        {"label": "五到十年", "from": 1825, "to": 3650, "cap": 20},
        {"label": "十到二十年", "from": 3650, "to": 7300, "cap": 12},
        {"label": "二十年以前", "from": 7300, "to": 999999, "cap": 8},
    ],
    "ctx_line_chars": 0,
    # 遗忘线：B 低于它的旧事永远不进上下文，不管桶里还有没有位置。
    # null = 不设线。-12 大约只挡掉「四十年、0.1 分、没被想起过」这种。
    "ctx_min_b": None,
    "ctx_refresh": 86400,
    "tier_cap": 0,
    "tier_chars": 0,

    # 工具 / 权限
    "tool_temperature": 0.6,
    "tool_rounds": 3,

    # 上网
    "search": True,
    "search_k": 5,
    "search_per_turn": 2,
    "fetch_per_turn": 2,

    # 其它
    "geo": True,
    "geo_ttl": 1800,
    "score_async": True,
    # 打分温度阶梯和权重；权重先按低温度更可信来配。
    "score_temps": [0.2, 0.5, 0.7],
    "score_weights": [2.0, 1.0, 1.0],
    "score_samples_per_temp": 1,
    # 第 i 轮等后面这么多轮再打分，让“后来改口”进入语境。
    "score_delay_turns": 4,
    # 后面一直没新对话时，最多等这么久也打分（秒）。
    "score_delay_seconds": 1800,
    # 每次新对话后，让打分模型看最近这么多轮已打分的对话，判断谁要重打。
    "score_review_turns": 10,
    "score_review_enabled": True,
    # 复评不直接覆盖：旧分/新分权重，单次最多移动多少。
    "score_revise_old_weight": 0.7,
    "score_revise_new_weight": 0.3,
    "score_revise_max_step": 0.2,
    "retry_interval": 600,
    "bot_token": "",

    # 想起判断：每轮结束后台问一次「这句话是从哪句旧事想起来的」。
    # 候选就是这一轮快照里的全部旧话，不设上限（和快照、历史一个路数）；
    # 它一天之内不变，放请求最前面能吃到前缀缓存。要限就写条数，0 = 不限。
    "recall_judge": True,
    "recall_candidates": 0,
    "recall_temperature": 0.2,
    # 同一句旧话在这个窗口内只记第一次（分钟）；0 = 不去重，每次都记。
    "recall_dedupe_minutes": 30,

    # 视频 / 音频理解：发视频或语音时，先让通义 Qwen3-Omni 写一段转述，
    # 再把这段字喂给空。没 key 或没装 dashscope 时自动跳过，只影响媒体描述。
    "omni_enabled": True,
    "omni_model": "qwen3.8-omni-flash",
    "omni_api_key": "",
    "omni_base_url": "https://dashscope.aliyuncs.com",
}


class Config:
    def __init__(self, path: Path):
        self.path = path
        self.data = dict(DEFAULTS)
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text(encoding="utf-8-sig")))
            except Exception:
                pass
        else:
            self.save()

    def __getattr__(self, name):
        try:
            return self.data[name]
        except KeyError as e:
            raise AttributeError(name) from e

    def save(self) -> None:
        self.path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ------------------------------------------------------------ 路径

    def _resolve(self, p: str):
        """相对路径一律相对程序目录，不依赖当前工作目录。"""
        if not p:
            return None
        path = Path(p)
        return path if path.is_absolute() else (self.path.parent / path)

    # ------------------------------------------------------------ 密钥

    def api_key_value(self) -> str:
        """key 只从 config.json 的 api_key 读。

        以前还支持 api.txt 和环境变量，现在统一到一处：
        出问题只看一个地方，也不会出现「改了 api.txt 却不生效」这种事。
        """
        return (self.data.get("api_key") or "").strip()

    # ------------------------------------------------------------ 模型

    def providers(self) -> list[dict]:
        """可用的模型列表，按「优先 → 备用」排好。

        `models` 里每项：id / label / base_url / model / api_key。
        没写 api_key 的，退回顶层 api_key（DeepSeek 那套老配置还能用）。
        没有 key 或者没有 base_url/model 的，直接跳过——不参与兜底。
        """
        prefer = str(self.data.get("model_prefer") or "").strip()
        default_key = self.api_key_value()
        rows = self.data.get("models")
        if not isinstance(rows, list) or not rows:
            # 老配置：只有一套 api_key/base_url/model
            rows = [{
                "id": "deepseek", "label": "DeepSeek",
                "base_url": self.data.get("base_url") or "https://api.deepseek.com",
                "model": self.data.get("model") or "deepseek-chat",
            }]

        out: list[dict] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("enabled") is False:
                continue
            base = str(row.get("base_url") or "").strip()
            name = str(row.get("model") or "").strip()
            if not base or not name:
                continue
            key = str(row.get("api_key") or "").strip() or default_key
            if not key:
                continue
            out.append({
                "id": str(row.get("id") or name),
                "label": str(row.get("label") or row.get("id") or name),
                "base_url": base,
                "model": name,
                "api_key": key,
                # 思考型模型要留够 token，不然正文一个字都出不来
                "max_tokens": int(row.get("max_tokens") or 0),
            })
        if prefer:
            out.sort(key=lambda p: 0 if p["id"] == prefer else 1)
        return out

    # ------------------------------------------------------------ 人设

    def persona_file(self):
        """返回人设 md 的真实路径；找不到返回 None。"""
        p = self._resolve(self.data.get("persona_path", ""))
        if p and p.exists():
            return p
        fb = self._resolve(self.data.get("persona_fallback", "persona.md"))
        if fb and fb.exists():
            return fb
        return None
