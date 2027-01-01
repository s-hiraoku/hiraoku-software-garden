# Hiraoku Software Garden

このリポジトリは、複数の対象リポジトリで作業するためのナーサリーです。[使い方ガイド](docs/guides/usage.md) と [概要設計書](docs/design/overview.md) を参照してください。用語の意味は[用語集](GLOSSARY.md)に合わせます。

- `python3 garden.py list` で対象リポジトリを探します。登録先とチェックの呼び出しは [garden.toml](garden.toml) にあります。
- 対象リポジトリで作業する前に、そのリポジトリの指示と作業手順を確認します。
- pstack を全対象リポジトリ共通の開発ハーネスとして使います。タスクの目的と完了条件を明確にし、小さく実装して、期待する挙動が確認できる証拠を残します。
- `python3 garden.py check <repo-id> [<repo-id> ...]` で登録済みのチェックを実行します。出力を確認し、対象のリポジトリとコミットを結果に添えます。
- 複数リポジトリで使える手順はナーサリーに置きます。対象固有の制約、ライブラリの選定と設定、検証ロジックは対象リポジトリに置きます。
- 設計方針を変更・拡張する前に、[ADR 一覧](docs/adr/README.md) の有効な決定を確認します。

## ルールと強制手段（Rule Table）

| ルール | 強制手段（単一オーナー / 自動検証） |
| --- | --- |
| バージョン文字列の原本は `src/garden/__init__.py` のみ | `tests/test_version.py` + `scripts/check_version_tag.py`（CI） |
| クラウドワーカーの下限 `MIN_WORKER_WORKFLOW_VERSION` は `garden.__version__` から導出し、`docs/guides/worker-cloud.md` の運用ピン（`nursery_ref`、`--nursery-ref`、`より古い`、`以降`）も同じ版にする。手書きの版タプルは置かない | `scripts/check_repo_invariants.py`（CI） |
| 現行版を示す文書のピン（`docs/guides/usage.md` の hub init `--nursery-ref` と「いまの `__version__`」、`docs/design/external-control-plane.md` の `--nursery-ref`、`docs/evolution/current-mvp.md` の「最新版は」「最新リリースは」）は `garden.__version__` と同じ版にする | `scripts/check_repo_invariants.py`（CI） |
| Markdown の相対リンクと `ADR-NNNN` 参照は実在するファイルを指し、`docs/adr/` の ADR は一覧に載せる | `scripts/check_repo_invariants.py`（CI） |
| 状態遷移・委譲単調性・収穫ゲート・提案からの着手許可等の 9 安全不変条件を壊さない | `.agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py`（CI） |
| 秘密・ローカル状態ファイルの原子的 0600 書込は `garden.core.fs_utils.atomic_write_private_bytes` を使う（PID 名 `.tmp` を手書きしない） | `src/garden/core/fs_utils.py` + `scripts/check_repo_invariants.py`（CI） |
| GitHub リモート解析・`gh` 認証身元取得は `garden.core.repo_identity`（`parse_repo_identity`）および `garden.control.issues`（`parse_github_owner_repo` / `fetch_authenticated_gh_login`）を使う | `src/garden/core/repo_identity.py` + `src/garden/control/issues.py` + `scripts/check_repo_invariants.py`（CI） |
| Git ref / ブランチ名検証は `garden.core.git_utils.is_valid_git_ref_name` を使う | `src/garden/core/git_utils.py` |
| 数値型チェック（`int` / `(int, float)`）で `bool` を通さない（`garden.core.fs_utils.is_strict_int` / `is_finite_number` を使う） | `scripts/check_repo_invariants.py`（AST 検証・CI） |
| OS 分岐（Linux 専用など）を含むモジュール間呼び出しの引数をシグネチャと一致させる | `scripts/check_repo_invariants.py`（静的 `inspect.signature` 検証・CI） |
| コントロールプレーン生成ワークフロー（`hub-watch.yml` / `worker.yml`）の `actions/checkout` は `persist-credentials: false` とし、`GARDEN_STATE_TOKEN` を `github.token` へフォールバックしない | `scripts/check_repo_invariants.py` + `tests/test_workflows.py`（CI） |
| `--catalog` / `--hub`（hub init の `--target` を含む）のコントロールプレーン解決は `_resolve_hub_target` だけが行い、サブコマンドは生のオプション値だけを渡す | `scripts/check_repo_invariants.py`（CI） |
| ローカル検証は空の `HOME` で実行し、`~/.gitconfig` や `gh` ログイン状態への暗黙依存を残さない | ローカル実行時の判断（CI はクリーンな `ubuntu-latest` で自動検証） |
