# my-orca-auto-bot-plugins

自律実行する Orca Bot 向けのプラグイン集です。初版の **Slack 作業報告** は、依頼・引き継ぎ・判断・結果に実質的な変化があったときに、その差分を案件ごとに記録します。

## 導入

Bot が動くホストに Orca CLI と Python 3.10 以降が必要です。状態の保存には macOS または Linux のローカルファイルシステムを使います。プラグインを導入した後は、新しいセッションで読み込みを確認してください。

### Codex

```sh
codex plugin marketplace add ykawase1011/my-orca-auto-bot-plugins
codex plugin add slack-reporting@my-orca-auto-bot-plugins
```

Bot が利用する Codex の設定でプラグインを有効にし、内容を確認して `/hooks` から `UserPromptSubmit` と `Stop` を信頼します。更新で内容が変わった場合は再確認してください。 [Codex のフック](https://learn.chatgpt.com/docs/hooks)

Bot 一体で先行確認するには、その Bot の作業ディレクトリだけに報告設定を置きます。プロジェクトの `.codex/hooks.json` から試す場合は、既存のフックに `python3 /絶対パス/slack-reporting/report.py hook codex start` を `UserPromptSubmit`、`python3 /絶対パス/slack-reporting/report.py hook codex stop` を `Stop` として追加し、同じ手順で対象フックを信頼します。マーケットプレイス版とプロジェクト版は同じ Bot に重ねて登録する必要はありません。

### Claude Code

```sh
claude plugin marketplace add ykawase1011/my-orca-auto-bot-plugins
claude plugin install slack-reporting@my-orca-auto-bot-plugins
```

Claude Code 内では `/plugin install slack-reporting --marketplace ykawase1011/my-orca-auto-bot-plugins` で導入できます。ローカルチェックアウトから試す場合は `claude --plugin-dir ./slack-reporting` を使います。 [Claude Code のフック](https://code.claude.com/docs/en/hooks)

### OpenCode 2

```sh
opencode2 plugin add github:ykawase1011/my-orca-auto-bot-plugins
```

ローカルチェックアウトから試す場合は `opencode.json(c)` の既存の `plugins` 配列にチェックアウトの絶対パスを追加できます。V2 の server plugin が `prompt`、`context`、`experimental.idle` を使います。Bot ごとの Orca 実行環境を継承するサーバーで使ってください。共有サーバーで Bot の環境が渡らない場合はフックが無効になります。 [OpenCode 2 のプラグイン](https://opencode.ai/docs/build/plugins) · [my-plugins の実装](https://github.com/ykawase1011/my-plugins/tree/754f192b7f80c09318ea1e8baa11c898b3b06088)

## Bot ごとの設定

1. Bot 専用の非公開チャンネルに、その Bot の Slack アプリを招待します。Slack 側でチャンネルが非公開であることを確認し、報告チャンネルを Bot の受信トリガーの対象から外します。報告以外の Slack トリガーには、必要に応じて人間の送信元を指定します。
2. Bot の作業ディレクトリに、Bot の実行ユーザーが所有する `.orca-slack-reporting.json` を作成し、`chmod 600 .orca-slack-reporting.json` を実行します。別の場所に置く場合は Bot の実行環境で `ORCA_SLACK_REPORT_CONFIG` に絶対パスを指定します。既存の Bot や一般セッションには設定を追加する必要はありません。

```json
{
  "enabled": true,
  "channel": "slack:TEXAMPLE:CEXAMPLE",
  "additional_channels": ["slack:TEXAMPLE:CSHARED"],
  "app_author": "Example Bot",
  "state_dir": "/absolute/path/to/private/bot-report-state"
}
```

`channel` は新規案件の既定の報告先です。`additional_channels` は、既存スレッドを引き継げる所管の非公開チャンネルを追加する任意欄です。いずれも Bot の `orca slack find` が返す参照を使い、Slack 側で公開範囲を確認してください。`app_author` は Bot の `orca slack read … --json` で自分のアプリが投稿したメッセージの `messages[].author` を確認して指定します。プラグインは投稿前に対象チャンネルの設定と Orca の所属・読み書き権限を確認します。

所管の非公開チャンネルがない Bot を先に導入する場合は、`"enabled": true` と `"local_only": true` を指定し、`channel` と `additional_channels` を省略します。`app_author` と `state_dir` は指定します。フックの読み込みと `native` のローカル記録が使えます。所管のチャンネルを確認できたら `local_only` を外して `channel` を指定すると、同じ状態ディレクトリの記録を引き継げます。

`state_dir` は Bot ごとに分け、モードを `0700` にします。同じ Bot の通常ターン、定期実行、再開は同じ状態を参照します。SQLite には報告文とルーティング情報が残ります。状態は Bot とともに管理し、運用中に削除したり同じ Bot で複数の未共有コピーを使ったりすると重複防止の履歴が失われます。設定にトークンは書きません。Orca が実行環境に渡す Bot セッション情報と権限で動きます。

## 案件の扱い

プロンプト用フックが Bot に記録手順を渡します。Bot は変化があったイベントだけを `record` で登録し、終了フックがキューを進めます。会話全文の取り込みや追加の要約ターンはありません。処理済みのイベント識別子と、直近の同種報告と実質同じ文面の再登録を抑止します。文意が同じ別表現の判定は Bot が記録前に行います。

| 入口 | ルートと案件 ID |
| --- | --- |
| Orca が元スレッドに返す Slack 依頼 | `native` と元のスレッド参照を登録します。会話の配信は Orca の元スレッドへの返信に任せます。登録はローカルに残り、プラグインは Slack を呼び出しません。 |
| Orca 直依頼 | `private` を使って案件 ID を付けます。最初の変更が親投稿になり、以後は同じスレッドに入ります。 |
| 定期実行 | 同じ案件の継続には同じ案件 ID を指定します。イベント ID は発生した変更を指す固定値にします。 |
| Bot 間の引き継ぎ・再開 | 案件 ID、ルート、親スレッド参照を引き継ぎます。別 Bot は自身の状態 DB と Slack 名義で、同じ親スレッドへ返信します。 |

ルートは案件作成時に固定されます。Bot が元スレッドの参照や Orca の配信先を確定できない場合は報告を保留します。`native` は「この返信は Orca が配送する」というローカル記録です。元スレッドへの返信は通常どおり Orca に返し、同じ内容を `private` にも登録すると二重配送になります。`native` は実際の配信の確認には使えません。

送る側は `thread --case …` で案件 ID、ルート、親スレッド参照を取得します。受け取る側は `private` の案件を最初に記録する前に、`bind-thread --case … --thread …` で同じ親を登録します。そのチャンネルが受け取る Bot の設定や Slack 権限の範囲外なら、担当者に確認するまで報告を保留します。重複防止の履歴は Bot ごとに持つため、引き継ぎ先は先に送信済みのイベントを再登録せず、自分の担当になってからの差分を記録します。

```sh
python3 /path/to/slack-reporting/report.py record \
  --case example-case --event decision-001 --kind decision \
  --route private --text '試験対象をサンプルデータに限定することを決めた。'
python3 /path/to/slack-reporting/report.py status
```

## 定期実行と送信の確認

既存の Bot 定期実行では、プロンプトに「同じ案件 ID を使い、変化があった場合だけ登録する」と指定します。Slack への自動結果配送も有効にすると別投稿が発生するため、報告をプラグインに任せる定期実行には Orca の `--results-to none` を指定します。Slack 起点で Orca が元スレッドに返す会話では、通常どおり Orca の配信設定を使います。

Orca の Codex ネイティブフックに Bot 用ツールトークンが渡らない場合は、Orca が付与したセッション情報で `orca bot connectors` に照会します。Bot と認識された場合にフックを実行し、Slack への書き込みもそのセッションの権限を使います。

後続ターンがない Bot には、同じ Bot の定期実行で `python3 /path/to/slack-reporting/report.py flush` を実行できます。結果の配送先は `none` にします。フックと `flush` は各回でキューまたは照合を 1 件進めます。自動リトライの確認用として Bot 自身の定期実行を使い、Orca の Bot 権限がない OS の cron からは呼び出さないでください。

- `status` の `hooks` で最終発火時刻と結果を確認でき、`outbox` で登録済みの未送信・未照合を検知できます。`no_change` は送信対象の登録がなかった状態です。フックは会話を読んで変化を判定しないため、Bot が `record` し損ねたイベントと、実際に変化がなかったターンは区別できません。
- チャンネルの事前確認に失敗したイベントは待機状態のままです。送信を呼ぶ直前に `uncertain` を保存します。Orca CLI が受付を返した場合も、Slack を読み、同じアプリのメッセージと不可視の照合用文字列を確認してから完了にします。
- タイムアウトや中断後は同じ宛先を再読取します。照合対象が見つからない間は新規送信を抑止し、同じ案件の後続も保留します。CLI や Slack が照合文字列を変換する場合も保留が続きます。読取結果にないことだけでは未送信の証明になりません。Orca の配送履歴などから未実行と確定できた場合に限り、担当者が `retry --case … --event … --verified-not-sent` で戻せます。
- フックは応答文に制御用の文字列を追加しません。Orca 管理の返信については、配信先の既定動作を確認してください。

## 検証と展開

```sh
npm test
```

回帰テストはダミーへの送信、同一案件の再開、受付と照合の分離、送信後の応答喪失、アクセス不備、ロック、native と無変化での Slack 呼び出しゼロを検証します。

| 実行環境 | 実測範囲 |
| --- | --- |
| Codex CLI 0.173.0 | 隔離した設定にマーケットプレイスから導入し、通常プロンプトと終了フックを実行 |
| Claude Code 2.1.335 | 隔離した設定で `--plugin-dir` から読み込み、通常プロンプトと終了フックを実行 |
| OpenCode 2.4.4 | 隔離した standalone サーバーの `plugins` から読み込み、通常プロンプトの context と `experimental.idle` を実行 |

実機 CLI の検証では 3 種ともローカルのダミーモデルとダミー送信先を使い、3 ターンで受付・照合・無変化を順に確認しました。送信呼び出しは各 1 回でした。

実 Slack では、既設の Orca Bot 一体に Codex のプロジェクトフックを一時導入しました。新規の通常 Bot セッションと一回限りの定期実行で、`Stop` が明示的な `flush` 呼び出しなしに送信と照合を進め、非公開チャンネルの同じ既存スレッドに Bot 名義の返信が各 1 件届きました。無変化時の追加投稿は 0 件でした。別 Bot の独立した状態 DB から同じ親へ返信する経路はダミー送信先で検証済みです。実 Slack 起点の自動返信と複数 Bot への実配布は未検証です。

組織内へ展開する際は、まず担当 Bot 一体で新しい通常セッションと定期実行を使い、非公開チャンネルで名義、親投稿と返信、無変化時の無投稿、元スレッドの二重配送がないことを確認します。停止する場合はその Bot の設定を無効にし、再開に備えて状態ディレクトリを保持します。
