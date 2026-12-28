# Architecture Decision Records (ADR)

このディレクトリには、**ナーサリー（`hiraoku-software-garden`）の思想・設計論・共通エンジンに関する重要な意思決定**を追記専用（append-only）で記録します。

- `docs/design/` は **現在の設計図（State）**、`docs/adr/` は **なぜそう決め、何を捨てたかの履歴（History）** です。
- 方針が変わったときは古い ADR を書き換えず、新しい ADR を追加して `Supersedes: <番号>` と明記します。
- コントロールプレーン固有の運用判断や対象プロダクト固有の技術選定は、必要になったときだけそれぞれの側の `docs/adr/`（任意）に閉じ込め、ここには**次の拡張でも使い回せるナーサリーの決定**だけを書きます。

## 一覧

| 番号 | タイトル | 状態 | 日付 |
| --- | --- | --- | --- |
| [0001](0001-nursery-as-core-asset-and-self-improvement.md) | ナーサリーを唯一の恒久資産とし、確率論から決定論への自己改善ループを中核に据える | Accepted | 2026-12-25 |
| [0002](0002-control-as-base-and-parts.md) | `garden.control` を土台と、設定で選ぶ部品に分ける | Accepted | 2026-12-27 |
