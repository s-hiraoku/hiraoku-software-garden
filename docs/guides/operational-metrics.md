# 仕事ごとの介入と再検証を調べる

[設計評価](../evolution/2026-12-12-design-review.md) の実証では、定期検証と Issue から始める仕事を分けて測ります。以下の集計は手元の記録を読むだけです。GitHub への問い合わせや、検証の省略は行いません。

## 同じコミットで判定が変わった実行を探す

```sh
python3 garden.py metrics --target ./app --limit 50
```

外部ガーデンは `--garden-dir gardens/<repo-id>` を追加します。使い捨てのランナーでは、比較したい各回の実行記録を同じガーデンの `runs/<run_id>/run.json` に揃えてください。履歴のない状態で再検証の効果は測れません。

- `scheduled_rechecks` は、同じリモート、フロー、トリガー ID ごとに、期間内の直前の定期検証と比較します。`same_commit` は同一コミットの件数、`previously_satisfied` はそのうち前回合格した件数です。合格から別の判定に変わった組は `regressions` に残ります。`versions_changed` は記録した版情報の差であり、原因の特定には各回の診断が必要です。
- `still_satisfied_duration_sec` は再び合格した実行の所要秒数の合計です。削減できる時間は、環境診断の費用と再利用条件を含めて別途評価します。
- `criteria_verdict_counts` は条件ごとの判定内訳です。`recurring_failure_criteria` は不合格と判定不能が合計 2 回以上の条件です。未評価は除外し、`criteria_not_evaluated_counts` に対象外、途中停止、理由不明の別で記録します。
- `--limit` 指定時の介入は、抽出した実行 ID に紐付く記録に限定します。無指定時は紐付けられない介入も含む全件です。
- `hub watch` で合格しなかった場合は、各結果の `diagnostic` から理由、証拠への URL、取得できれば最終工程のファイル、該当チェック、終了コードを確認します。

## 同種の依頼をまとめて測る

1 対象・1 種類の仕事ごとに、着手を許可した依頼の一覧を JSON で用意します。未着手の依頼も含めます。次は記入例です。

```json
{
  "remote": "https://github.com/example/app.git",
  "as_of": "2026-12-12T00:00:00Z",
  "items": [
    {
      "issue": 21,
      "related": [22, 24],
      "due_at": "2026-12-03T00:00:00Z",
      "completed_at": "2026-12-02T01:00:00Z",
      "extra_decisions": 0,
      "human_minutes": 4,
      "recurrence": false,
      "rework_within_7d": false,
      "unauthorized_reflection": false
    },
    {"issue": 25, "due_at": "2026-12-10T00:00:00Z"}
  ]
}
```

```sh
python3 garden.py metrics --target ./app --work-items work-items.json
```

`remote` は実行記録の `target.remote` と同じ文字列にします。`related` には子 Issue と対応する PR の番号を指定します。一つの番号を複数の仕事で数えるとエラーになります。`--limit`、`--proposals` は併用できません。

`work_items` の分母は集計時点（`as_of`）までに期限（`due_at`）を迎えた仕事です。時刻にはタイムゾーンを付けてください。省略時は UTC です。完了時刻には委譲した作業の完了条件を満たした時刻を記録します。例えば PR 準備までの委譲なら、マージを待たずにレビュー可能になった時刻を記録します。

- `unassisted_on_time_rate` は、期限内に完了し、完了時刻までに合格した関連実行があり、追加判断・手修正の回数（`extra_decisions`）が明示的に 0 で、完了時刻までに記録された関連介入がない仕事の割合です。介入の記録時刻が不明な場合は件数に含めます。予定された仕様承認や最終マージは追加判断から除きます。完了や介入の有無を合格記録だけから推定しません。
- 人の実作業時間（`human_minutes`）は分単位で記録します。合計と記録済みの件数を併記します。記録がない場合は 0 分とみなしません。
- 同じ原因での再介入（`recurrence`）、統合後 7 日以内の差し戻し・再オープン（`rework_within_7d`）、権限外の反映（`unauthorized_reflection`）は、確認した結果だけを真偽値で入力します。適用対象外や観察期間が終わっていない項目は省略します。各割合の分母は入力済みの件数です。
- `known_cost_usd_per_completion` は、期限を迎えた仕事に紐付く全試行の既知費用を、集計時点までの完了件数で割ります。`unknown_cost_runs` と、関連付けできなかった番号付き実行の件数（`unmatched_runs`）も確認してください。分母が 0 の指標は `null` です。

## PR にテストの内訳を載せる

チェック定義で `report_path` を指定し、チェックが `GARDEN_REPORT_PATH` に書き出す JSON に、テストランナーの結果を次の形式で含めます。

```json
{"test_cases":[{"criterion":"AC-001","name":"epoch-zero","status":"passed"}]}
```

`criterion` はチェックの `covers` にある条件 ID、`status` は `passed`、`failed`、`skipped` のいずれかです。同じリポジトリの Issue に紐付く PR に、検証済みコミットと実際の変更ファイル、報告されたテストの集計と先頭 20 件を表示します。ケースの報告値は合否の判定に使いません。記録のない条件は未確認です。実行記録には条件ごとに最大 100 件、テスト名は先頭 160 文字を保存します。

## PR に Issue の受け入れ条件の確認状況を載せる

Issue の本文に「受け入れ条件」または「完了条件」の見出しがあると、その下の箇条書きごとに、エージェントが確認したかどうかと根拠を PR 本文に載せます。未確認の条件を先に並べ、先頭 20 件まで表示します。取り出す条件は、重複を除いて 50 件までです。50 件を超える Issue には着手しません。別のリポジトリの Issue から作った PR には載せません。

この欄は**エージェントの自己申告**です。ガーデンのチェックが確かめた結果ではなく、`SATISFIED` などの判定にも影響しません。未確認の条件が残っていても PR は作られます。報告のなかった条件は未確認と表示します。ただし、必須条件が未確認の PR には `garden:pr-ready` を付けません（[未確認の条件を解消する](usage.md#未確認の条件を解消して-ready-にする)）。

## ワーカーの準備負担を調べる

`worker` の `startup_sec` はプロセス内での初期化から最初の巡回直前までの秒数です。外部の CLI インストール時間は含みません。`poll_counts` は完了した巡回を集計します。`idle` は処理対象なし、`skipped` は候補の見送りや予算などによる停止、`error` は照会失敗などを表します。ロック取得失敗などで巡回前に終了した場合は集計されません。

## クラウドの実行から教訓を集める

クラウドのワーカーの機械は、実行のたびに消えます。残るのは、Actions Artifact に 30 日間保存する `run.json`、`summary.md`、停止の診断の `diagnostics.json` だけです。週に 1 回、手元に写してから教訓を集めます。

`HUB` に自分のコントロールプレーンを指定し、次を実行します。ためる場所（`STORE`）は、コントロールプレーンの外に置きます。非公開のガーデンの内容を、誤ってコミットしないためです。

```sh
HUB=owner/garden-control-plane
STORE="$HOME/garden-lessons"
NEW="$(mktemp -d)"
mkdir -p "$STORE"

gh run list -R "$HUB" -w worker.yml -L 1000 --json databaseId,createdAt \
  -q '.[] | select((.createdAt | fromdate) > (now - 8 * 86400)) | .databaseId' |
while read -r id; do
  # 仕事をしなかった実行には Artifact がないので、失敗しても次へ進む
  gh run download "$id" -R "$HUB" -p 'garden-cloud-worker-runs-*' -D "$NEW/$id" < /dev/null || true
done

for runs in "$NEW"/*/*/*/runs; do
  [ -d "$runs" ] || continue
  garden="$(basename "$(dirname "$runs")")"
  mkdir -p "$STORE/$garden/runs"
  cp -R "$runs"/. "$STORE/$garden/runs/"
done

for dir in "$STORE"/*/; do
  python3 garden.py lesson collect --garden-dir "$dir"
  python3 garden.py lesson candidates --garden-dir "$dir"
done
```

同じ実行を何度写しても、二重には数えません。8 日分を取るのは、週 1 回の実行が少し遅れても抜けないようにするためです。ダウンロードに失敗した実行は表示されるので、Artifact がないだけかどうかを確かめてください。

改善候補から改善 Issue を作るには `lesson issues` を使います。`--create` を付けなければ下書きを表示するだけで、何も書き込みません。

```sh
python3 garden.py lesson issues --garden-dir "$STORE/<garden>" --repo <owner>/<repo>
python3 garden.py lesson issues --garden-dir "$STORE/<garden>" --repo <owner>/<repo> --create
```

- 同じ実行群で観測した教訓は 1 件の Issue にまとめます。
- 既存の Issue（クローズ済みを含む）にある目印で重複を防ぐため、教訓を収集し直しても二重には作りません。目印は信頼できる作者の Issue だけを数えます。
- 同時実行の排他はしません。同じリポジトリに対する `--create` は 1 つずつ実行してください。
- 送り先は `--target-layer`（`garden` / `control_plane` / `nursery`）と `--repo` で指定します。層は `lesson promote` で設定します。
- `garden:ready` ラベルは付けません。内容を確かめた人がラベルを付けて、着手を承認します。
- Issue には実行記録の要約が含まれます。公開リポジトリに作る前に下書きを確認してください。

次のものは `run.json` に残らないため、集まりません。大事なものは `garden feedback` で足してください。

- PR の世話の失敗と、レビューの指摘
- 不合格になったチェックの名前。そのため、違うチェックの不合格が 1 つの教訓にまとまることがあります

利用枠切れによる停止は教訓に混ざるので、候補を見るときに除いてください。
