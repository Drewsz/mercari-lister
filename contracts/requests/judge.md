# Requests from judge

1. **`JudgeResult.prompt_version: str = ""`** (and the store keeps it). Why: after tuning, old and
   new verdicts cannot be told apart. Meanwhile: `dealfinder.judge.PROMPT_VERSION` is exported and
   written to the log with each verdict.
2. **`ReadConfig.effort: Literal["low", "medium", "high"] = "medium"`, passed on in
   `AIRequest.effort`.** Why: effort is the main control over thinking, so over cost and quality,
   and T1 will want to tune it per read. Meanwhile: one constant, `EFFORT` in `judge/client.py`.
3. **For information: "at most 2 calls at once" is per process**, as `PaidAI` says. The live app and
   an evaluation run together can make 4 on the shared key. Do not run both at once, or ask for a
   lock file path in `StorageConfig`. The spend caps do hold across processes.
