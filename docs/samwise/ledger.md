# samwise の台帳

このリポジトリに安全策がそろっているかを、正しさの 7 層に沿って 1 行ずつ確かめる表です。`check` はリポジトリの最上位で動かすシェルの 1 行で、終了コード 0 なら `pass` です。表の中の `\|` は `|` と読み替えて実行します。

- 層: 1 形（型と境界）、2 静的解析、3 テスト、4 形式手法、5 実行時、6 フィードバックループ、7 エージェントの判断
- `fail` は安全策がまだ無いという意味で、今動いているものが壊れているという意味ではありません。
- `manual` はコマンドで確かめられない行です。

| id | layer | row | check | status | note |
| --- | --- | --- | --- | --- | --- |
| no-runtime-deps | 1 | 実行時の依存パッケージが 0 個のまま | `python3 -c 'import tomllib;exit(tomllib.load(open("pyproject.toml","rb"))["project"]["dependencies"]!=[])'` | pass |  |
| module-direction | 1 | src/garden のモジュールの依存の向きを決めた規則が CI で動く | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE '\b(lint-imports\|import-linter\|tach check)\b' \|\| grep -qE '^ +\*check_(import\|module)_(direction\|boundar)' scripts/check_repo_invariants.py` | pass | ADR-0001 Phase 1 で `check_module_direction` を追加。 |
| repo-invariants | 2 | リポジトリ固有の静的検査（bool の混入、呼び出しの引数、重複ヘルパーなど）が通り、CI でも動く | `python3 scripts/check_repo_invariants.py && grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE 'run: python3 scripts/check_repo_invariants\.py'` | pass |  |
| doc-references | 2 | Markdown の相対リンクと ADR 参照が実在し、ADR 一覧と一致する | `python3 -c 'import runpy,pathlib; m=runpy.run_path("scripts/check_repo_invariants.py"); raise SystemExit(bool(m["check_doc_references"](pathlib.Path("."))))'` | pass | `#174` の旧パスリンクと `#208` の存在しない ADR 参照を止める。 |
| type-check-ci | 2 | Python の型検査が CI で動く | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE '\b(mypy\|pyright\|basedpyright\|ty check)\b'` | fail | src/garden には `# type: ignore` があるが、読む道具が動いていない。 |
| lint-ci | 2 | Python の一般的な lint と未使用コードの検出が CI で動く | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE '\b(ruff\|flake8\|pylint)\b'` | fail |  |
| tests-ci | 3 | カタログの互換テストと tests/ 全体が CI で動く | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE 'run: python3 -m unittest test_garden\.py' && grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE 'run: python3 -m unittest discover -s tests'` | pass |  |
| property-tests | 3 | garden.toml、仕様、Issue の読み取りを、性質ベースのテストか fuzzing で確かめる | `git grep -qE '^ *(from\|import) (hypothesis\|atheris)' -- tests` | fail |  |
| mutation-tests | 3 | エンジンとガードの変異テストが CI で動く | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE '\b(mutmut\|cosmic-ray)\b'` | fail |  |
| wheel-smoke-ci | 3 | wheel を作って入れ、入れた garden コマンドが動くことを CI で確かめる | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE '(uvx\|pipx run\|uv tool run) .*(--from\|--spec)[ =].* garden( \|$)' \|\| { grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE '(pip\|pipx\|uv tool) install .*(dist/\|\.whl\| \.)' && grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE 'run: garden( \|$)'; }` | pass | `ci.yml` の `wheel-smoke` ジョブで導入と `garden --version` を検証。 |
| formal-ci | 4 | 形式検証（9 個の安全不変条件の全数探索）が CI で動く | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE 'run: python3 \.agents/skills/formal-verify-garden-engine/scripts/verify_invariants\.py'` | pass |  |
| formal-sync | 4 | 形式検証が対象にするコードが、最後に同期した指紋から変わっていない | `python3 -c 'import runpy,pathlib;m=runpy.run_path(".agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py");exit(bool(m["source_fingerprint_drift"](pathlib.Path("."))))'` | pass | コミットではなく sha256 の指紋で同期を記録している。 |
| formal-pr-care | 4 | ワーカーの PR の世話（ラベル、直しの繰り返し、引き継ぎ）も形式検証の対象に入っている | `python3 -c 'import runpy;exit("src/garden/control/pr_watch.py" not in runpy.run_path(".agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py")["WATCHED_SOURCE_FILES"])'` | fail | 今は結合テストだけで確かめている。 |
| worker-race-sim | 5 | 複数のワーカーが状態ストアを取り合う動きを、決定的なシミュレーションで再現できる | manual | manual | どの道具で作るか決めてから、コマンドに置き換える。 |
| same-command | 6 | CI の検査をすべて動かす 1 つのコマンドがあり、CI も同じものを使う | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -qE 'run: python3 scripts/verify\.py$' && for c in check_repo_invariants test_garden discover verify_invariants; do grep -v '^ *#' scripts/verify.py \| grep -q $c \|\| exit 1; done` | pass | `scripts/verify.py` を追加し、`ci.yml` でも実行。 |
| main-ci | 6 | マージした後の main でも、テストと形式検証が動く | `P=$(sed -n '/^  push:/,/^ \{0,2\}[a-z_]*:/p' .github/workflows/ci.yml) && [ -n "$P" ] && ! echo "$P" \| grep -qE '^    (paths\|tags\|branches-ignore)' && { ! echo "$P" \| grep -q '^    branches:' \|\| echo "$P" \| grep -qw main; } && grep -qE '^ *(- )?run: python3 -m unittest discover' .github/workflows/ci.yml && grep -qE '^ *(- )?run: python3 .*/verify_invariants\.py' .github/workflows/ci.yml` | pass |  |
| python-matrix | 6 | 対応する最も古い Python（3.11）と、より新しい版の両方で CI が動く | `grep -hvE '^ *(#\|(- )?name:\|(- )?(run: *)?echo )' .github/workflows/*.yml \| grep -E 'python(-version)?: *\[' \| grep -F 3.11 \| grep -qE '3\.1[2-9]'` | pass | `ci.yml` で Python 3.11 と 3.13 のマトリクスを実行。 |
| actions-pinned | 6 | GitHub Actions がすべてコミット SHA で固定されている | `! grep -hE '^ *(- )?uses: ' .github/workflows/*.yml \| grep -vE 'uses: \./\|@[0-9a-f]{40}( \|$)' \| grep -q .` | fail |  |
| job-timeouts | 6 | このリポジトリの workflow に書いた job すべてに時間の上限がある | `for f in .github/workflows/*.yml; do [ "$(grep -c '^ *runs-on:' "$f")" -le "$(grep -c '^    timeout-minutes:' "$f")" ] \|\| exit 1; done` | fail |  |
| rules-enforced | 7 | 決まりは AGENTS.md のルール表ではなく検査が持ち、違反で検査が落ちることをテストで確かめている | `! grep -q '^\| ルール ' AGENTS.md && python3 -m unittest tests.test_repo_invariants` | pass | 2027-01-01 に表をなくし、Git ref の手書き検証も検査に移した。 |
| formal-skill-sync | 7 | 形式検証スキルの説明が、指紋で見張っているファイルをすべて挙げている | `python3 -c 'import runpy,pathlib;m=runpy.run_path(".agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py");t=pathlib.Path(".agents/skills/formal-verify-garden-engine/SKILL.md").read_text().split("## Invariants checked")[0];exit(any("`"+f+"`" not in t for f in m["WATCHED_SOURCE_FILES"]))'` | pass | 8 ファイルすべてを `SKILL.md` へ明記。 |

## 調査の記録

- 2026-12-23: 初回の調査。20 行を追加した（pass 6、fail 13、manual 1）。すべての check を 2 回ずつ実行した。pass の行は、写しの中で安全策を外すと fail になることを、fail の行は、写しの中で安全策を足すと pass になることを確かめた。
- 2027-01-01: AGENTS.md のルール表を検査へ移し、`rules-enforced` の行を新しい形に書き直した（fail から pass）。
- 2027-01-01: `doc-references` を追加した。`#174` 直前の木では相対リンク 2 件が落ち、`#208` の木では存在しない ADR 参照と一覧漏れが落ちる。現行 HEAD では通る。
