<!-- garden:v1 kind=spec_question run_id=20261201T001020Z-cfbc4413 idempotency_key=cfbc441360347299 verdict=NEEDS_HUMAN commit=0e76ac2 -->
### [Garden] 仕様の判断が必要です（`verify_and_fix`）

- **対象版**: `0e76ac2` / **承認済み仕様**: `message-relay` v1 (`15c5538`)
- **判定**: `NEEDS_HUMAN`（所要 28.9s / 再試行 1回 / 費用 $0.00）

| 条件 ID | 判定 | 根拠チェック | 備考 / 未確認の点 |
| --- | --- | --- | --- |
| `AC-001` | `satisfied` | `toolchain` | なし |
| `AC-002` | `unsatisfied` | `relay_e2e` | command exited with code 1 |
| `INV-001` | `unsatisfied` | `relay_e2e` | command exited with code 1 |
| `INV-002` | `unsatisfied` | `relay_e2e` | command exited with code 1 |

#### 人に求める判断 / 詳細
- **理由**: `needs_spec_decision`
- **詳細**: No files changed. The approved specification does not define the replay-bound message ID prefix, while makeReplayBoundMessageId emits rm1. and replayBoundSentAt accepts rm2.; choosing either would change wire-format policy without specification authority.
- **決めてほしい問い**: Which replay-bound message ID prefix is canonical for message-relay v1?
- **選択肢**: {'value': 'rm1', 'description': 'Keep rm1. as the canonical prefix and update parsing/validation to accept rm1.'} / {'value': 'rm2', 'description': 'Migrate the canonical wire prefix to rm2. and update generation and validation accordingly.'}
- **影響**: The decision determines the externally visible message ID wire format and compatibility with existing rm1 identifiers.
- **保留している仕事**: Cannot safely align makeReplayBoundMessageId, replayBoundSentAt, and parseSubmission until the canonical prefix is specified.
