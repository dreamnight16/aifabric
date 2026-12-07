"""Task-type classifier.

Maps a prompt (typically the last user message, plus an optional system
prompt) to a TaskType. Pure keyword/scoring heuristics by default; can be
augmented with a model-assisted pass (config.routing.classify_with_model)
but that adds latency and is off by default for predictability.

Priority ordering resolves ties so that "reasoning" wins over "coding" and
"simple" never masks a clearly hard request.
"""

from __future__ import annotations

import re
from enum import Enum


class TaskType(str, Enum):
    SIMPLE = "simple"  # trivial/quick → backup 4B
    CODING = "coding"  # regular code work → primary 9B
    CODE_DEBUG = "code_debug"  # complex bug → primary R1 14B (reasoning)
    REASONING = "reasoning"  # math/DP/graph/proof/scientific → R1 14B
    AGENT = "agent"  # multi-step tool use (Claude Code style) → 9B
    GENERAL = "general"  # default fallback → 9B


# Priority lowers resolution of ties: higher index wins (checked last is a
# symptom, but we instead pick by (count, priority) where priority is precomputed).
_TASK_PRIORITY = {
    TaskType.REASONING: 6,
    TaskType.CODE_DEBUG: 5,
    TaskType.CODING: 4,
    TaskType.AGENT: 3,
    TaskType.GENERAL: 2,
    TaskType.SIMPLE: 1,
}

_KEYWORDS: dict[TaskType, list[str]] = {
    TaskType.REASONING: [
        "证明",
        "proof",
        "推导",
        "推导过程",
        "数学",
        "图论",
        "动态规划",
        "状态设计",
        "为什么.*不成立",
        "不成立",
        "复杂度",
        "o\\(n",
        "icpc",
        "算法竞赛",
        "定理",
        "不等式",
        "概率",
        "期望",
        "科研",
        "论证",
        "模型推导",
        "优化问题",
        "最优解",
        r"\bnp\b",
        "recurrence",
        "greedy proof",
        "正确性证明",
        "复杂度分析",
        "严格证明",
        "为什么.*这个.*dp",
        "图算法",
        "最短路径",
        "最大流",
        "博弈",
        "数理",
    ],
    TaskType.CODE_DEBUG: [
        "bug",
        "debug",
        "崩溃",
        "报错",
        "异常",
        "exception",
        "堆栈",
        "stack trace",
        "segfault",
        "越界",
        "内存泄漏",
        "为什么会报错",
        "为什么.*失败",
        "编译错误",
        "runtime error",
        r"\btle\b",
        r"\bwa\b",
        r"\bre\b",
        "段错误",
        "死锁",
        "concurrency bug",
    ],
    TaskType.CODING: [
        "代码",
        "code",
        "编程",
        "c\\+\\+",
        "cpp",
        "python",
        "java",
        "go ",
        "rust",
        "函数",
        "实现",
        "implement",
        "写一个",
        "写个",
        "编写",
        "脚本",
        "script",
        "编译",
        "调接口",
        "interface",
        "sql",
        "查询",
        "regex",
        "正则",
        "数据结构",
        "数据结构题",
        "写一段",
        "leetcode",
        "力扣",
        "单例",
        "class",
        "function",
    ],
    TaskType.AGENT: [
        "多步",
        "工具调用",
        "tool",
        "修改这",
        "测试",
        "执行",
        "git",
        "run",
        "构建",
        "patch",
        "重构",
        "写测试",
        "修改代码",
        "检查文件",
        "创建文件",
        "读取文件",
        "打开",
        "新增",
        "删掉",
        "加一个新",
    ],
    TaskType.SIMPLE: [
        "一句话",
        "重命名",
        "rename",
        "改个变量",
        "变量名",
        "变量",
        "简短",
        "短一点",
        "格式",
        "格式化",
        "formatt",
        "typo",
        "拼写",
        "简要",
        "简单",
        "快速",
        "标点",
        "翻译这个词",
        "定义",
        "解释这个词",
        "错别字",
        "大小写",
    ],
}


def _score(text: str, task: TaskType) -> int:
    total = 0
    for pattern in _KEYWORDS.get(task, []):
        if re.search(pattern, text, flags=re.IGNORECASE):
            total += 1
    return total


def classify(prompt: str, system_prompt: str = "", request_task: str | None = None) -> TaskType:
    """Return a TaskType for the given prompt.

    `request_task` (from the API's non-standard `task` field) overrides
    heuristic classification entirely.
    """
    if request_task:
        normalized = request_task.strip().lower()
        for t in TaskType:
            if t.value == normalized:
                return t

    blob = f"{system_prompt}\n{prompt}".lower()
    scored: list[tuple[int, int, TaskType]] = [
        (_score(blob, task), _TASK_PRIORITY[task], task) for task in TaskType
    ]
    # Only signals with a non-zero match count can win; tie broken by priority.
    candidates = [s for s in scored if s[0] > 0]
    if not candidates:
        return TaskType.GENERAL
    return max(candidates, key=lambda s: (s[0], s[1]))[2]
