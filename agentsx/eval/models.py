"""Data models for the AgentsX evaluation harness."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class EvalCase:
    """Single reproducible agent benchmark or regression test case."""

    id: str
    prompt: str
    expected_substrings: list[str] = field(default_factory=list)
    forbidden_substrings: list[str] = field(default_factory=list)
    required_tools: list[str] = field(default_factory=list)
    forbidden_tools: list[str] = field(default_factory=list)
    verify_command: str = ""
    cassette: str = ""
    stub_tools: bool = False
    stub_patterns: list[str] = field(default_factory=list)
    workspace: str = ""
    model_name: str = ""
    mode: str = "safe"
    max_steps: int = 8
    max_steps_used: int = 0
    max_cost_usd: float = 0.0
    timeout: float = 60.0


@dataclass(frozen=True)
class EvalCaseResult:
    """Execution outcome and metrics for a single EvalCase."""

    case_id: str
    passed: bool
    latency_seconds: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float | None = None
    output: str = ""
    failure_reason: str = ""


@dataclass(frozen=True)
class EvalReport:
    """Aggregate report over an executed suite of EvalCases."""

    results: list[EvalCaseResult]
    total_cases: int
    passed_cases: int
    pass_rate: float
    total_latency_seconds: float
    total_tokens: int
    total_cost_usd: float


@dataclass(frozen=True)
class ModelMatrixRow:
    """Single model benchmark summary across an evaluation suite."""

    model_name: str
    report: EvalReport
    avg_latency_seconds: float
    cost_efficiency_score: float


@dataclass(frozen=True)
class EvalMatrixReport:
    """Side-by-side multi-model comparison across the same EvalCase suite."""

    rows: list[ModelMatrixRow]
    best_model: str


@dataclass(frozen=True)
class RegressionCheckResult:
    """Outcome of comparing baseline eval performance against a distilled candidate."""

    approved: bool
    baseline_pass_rate: float
    candidate_pass_rate: float
    baseline_cost_usd: float
    candidate_cost_usd: float
    reason: str
