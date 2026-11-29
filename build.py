# -*- coding: utf-8 -*-
"""
123Tube ビルダー（GitHub Actions 上で単体実行する自己完結版）

ローカルの scripts/yt_matome_*.py と違い、PCや水槽botのトークンに一切依存しない。
認証は環境変数 YT_API_KEY（GitHub Secrets）のAPIキーのみ。Python標準ライブラリだけで動く。

YouTube API Services 規約の遵守点:
  - 公式 Data API v3 のみ使用（HTMLスクレイピングは行わない）
  - 毎日このスクリプトが全データを取り直す＝「APIデータの保存は30日以内」を自動で満たす
  - 動画は youtube.com の視聴ページへリンクするだけ。サムネもGoogle側URLを直参照
  - サイト名に YouTube / YT を含めない（ブランドガイドライン準拠。名称は 123Tube）

観られない動画をランキングに載せない仕組み（2026-08-26 内田さん指摘で追加）:
  - 削除・非公開になった動画は videos.list のレスポンスから消えるため自動で落ちる
  - 消えないのに日本では観られないもの（年齢制限 / regionRestriction で日本がブロック）は
    unplayable() で明示的に弾く
  - 弾いた分は再生数順に並べ直したあと上位を切るので、**下位が自動で繰り上がる**
  - 除外が起きた日は件数と理由を必ずログに出す（握り潰さない）

クォータ: search.list=100u / videos.list=1u / mostPopular=1u
  → 検索21本 + 各種 = 約2,120u（1日上限10,000）
  ⚠️ search.list には総合10,000とは**別枠の日次上限**('Search Queries per day')がある。
     ここが先に尽きると chart=mostPopular は通るのに search だけ429になる。
     期間指定の補完は FALLBACK_MAX 件までに制限してこれを守る。
"""
import json, os, re, sys, html, datetime, urllib.parse, urllib.request, zlib

HERE = os.path.dirname(os.path.abspath(__file__))
API_KEY = os.environ.get('YT_API_KEY', '').strip()
REGION, LIST_N = 'JP', 20
# ── エディション切替（2026-09-03 追加） ─────────────────────────────
# 英語版「Japan Buzz」を同じビルダーで作るための唯一の分岐点。
# 既定値はここに書いた通り＝日本版そのもの。configure_edition('en') を呼んだ時だけ
# 下の値を英語版用に上書きする（呼ばなければ日本版の挙動は1ミリも変わらない）。
EDITION = 'jp'
LANG = 'ja'                                   # search.list の relevanceLanguage
TEMPLATE_FILE = os.path.join(HERE, 'template.html')
SITEMAP = os.path.join(HERE, 'sitemap.xml')
# ジャンルタブが「歴代ランキング」になって中身が入れ替わらない問題への対処。
# この日数以内に公開された動画の中での再生数順にする（2026-08-26 追加）。
# 広げるほど殿堂入り寄り・狭めるほど日替わり寄りになる。ここ1箇所で調整できる。
# 🚨 2026-08-27 内田さん指摘「今日のベスト3が公開356日前とか。これだと今日じゃない」で全面見直し。
#    実測: 18タブ中17タブのベスト3に30日超が居座り、最悪は「痛い」の1954日(5.3年)前だった。
#    真因は ①窓が90日と広い ②足りないと1年→無制限まで下がる階段 ③伸びデータが薄い日は
#    総再生数順に落ちる＝古い動画ほど有利、の3つが重なっていたこと。
#    → 上の段は「直近7日」を基準にし、足りなければ 14→30日まで**しか**広げない。
#      30日より前は下の段(殿堂入り)の担当。上の段には二度と載せない。
FRESH_DAYS = 7
TODAY_MAX_AGE = 30      # 最終防波堤。何があっても**上の段(ベスト3)**にこれより古い動画は出さない
# 🚨 2026-09-02 内田さん指摘「今日のベスト3に3〜6日前が入っている。毎日見る人には困る」。
#    実測(8/28〜9/2の6ビルド): ベスト3に **6日連続で居座った動画が13本**、通常タブのベスト3は
#    公開16〜26日前が普通だった。上限(14/30日)の内側なら何日前でも同列に扱っていたのが原因。
#    → ベスト3は「いちばん新しい層」から順に埋める。旬タブは 3日→7日→14日、通常タブは 7日→14日→30日。
#      新しい層に3本(別チャンネル)あれば古い層は見ない。
HOT_TIERS = (3, 7, 14)
NORMAL_TIERS = (7, 14, 30)
# 同じ動画がベスト3に居られる連続日数。内田さん「1〜2日で伸び続けているものは可」(2026-08-27)に合わせて2日。
# 3日目からは4位以下へ下げる（消さない）。data.json の各動画に streak を持たせて数える。
TOP3_MAX_STREAK = 2
# 🚨 2026-10-09 内田さん指摘「お金・アニメが全然更新されていない気がする」。
#    実測(9/19〜10/9 の21ビルド): ビルドは毎日成功していたが、検索で作る棚の入れ替わりは
#    お金 0〜6本/日・アニメ 1〜6本・飯うま 1〜4本・かわいい 0〜2本・おもしろ 0〜4本。
#    総合15本前後・ゲーム19本前後と比べれば「昨日と同じ顔ぶれ」に見えて当然だった。
#    ベスト3には 8/27・9/02 に鮮度の決まりを入れたが、4位以下には何の決まりも無かった。
#    → 棚に出た**通算**日数を数え、上限に達した動画は後ろへ回す（消さない。代わりが無い日は残る）。
#      「連続」でなく「通算」なのは、連続だと1日外れただけで数え直しになり、伸びの大きい動画が
#      「4日出て1日休む」を繰り返すだけになるため。data.json の各棚に shelf_days を持たせて数える。
SHELF_MAX_DAYS = 4          # 通常タブ
HOT_SHELF_MAX_DAYS = 3      # 旬タブ
# 前日比の無い動画（＝今日初めて候補に入った動画）のうち、公開からこの日数以内のものは
# 「1日あたりの再生数」を伸びの代わりに使って伸び順の列へ混ぜる。これが無いと新着は初日かならず
# 列の最後尾になり、20位の外で1日待たされる（翌日からは本物の前日比で並ぶ）。
# 日数は新着の検索の窓（最長7日）に合わせてある。再生数は公開直後に偏るので、4日目以降の動画は
# 平均の半分を今の伸びとみなす（PACE_LATE）。
PACE_MAX_AGE = 7
PACE_LATE = 0.5
# 新顔がこの本数以下の日を「入れ替わりが少ない日」として数える（各棚の quiet_days）。
# 監視(scripts/check_123tube.py)が日数で読む。判定でなく日数を残すのは、同じ滞りが何日続いても
# 「既知」として見えなくならないようにするため（CLAUDE.md 最上位ルール(-0.4)）。
QUIET_NEW = 1

# ── 4位以下（ランキング表）を埋める枠 ───────────────────────────────
# 内田さん指定 2026-08-27:「足らない分はお勧めみたいなやつで1ヶ月ぐらいで流行ってる動画を
# ランクアップさせて20ぐらい埋めちゃえばいい。1位から4位までしかないのはまずい。
# ただしその基準はあなたが考えて、人が見たいと思うやつを入れて」
#   → 検索は**この31日の窓で1回だけ**投げ、そこから
#       ベスト3 = 上限(旬14日/通常30日)以内だけ
#       4位以下 = 残り全部を「おすすめ順」で
#     に振り分ける。7日→14日→30日と何度も投げていた以前より**検索回数はむしろ減る**。
# 🚨 検索の日次枠は **16:00 JST 境界（PT深夜0時）**。つまり「夕方以降の手作業」と
#    「翌朝06:10の自動ビルド」は**同じ枠を共有する**。2026-08-26 の夜に作り込んだせいで
#    翌朝のビルドが枯れて carry-over に落ちた（実測で上限はおよそ50回/日）。
#    → 全テーマを **1クエリ** に統一して、1回のビルドの検索を約24回→約12回へ半減させた。
#      2クエリで母数を稼ぐより、**実測で本数が出る1語を選ぶ**ほうが効く（痛い・アニメ・感動で実証）。
FILL_DAYS = 31
# 旬タブ(エンタメ・アイドル・ニュース・音楽・お金)の4位以下は14日まで。
# 2026-09-02: エンタメの末尾に 8/2 公開の訃報動画が31日間毎日出続けていた（内田さん指摘「今日の11番がいつも同じ」）。
# 旬タブでは2週間前の話題はもう「今日の棚」に置く情報ではない。検索の窓もこの日数にする＝検索回数は増えない。
HOT_FILL_DAYS = 14
FILL_MIN_VIEWS = 2000   # これ未満は「おすすめ」として並べるには弱いので入れない
# ── 検索プールの再利用（2026-09-02 新設） ─────────────────────────────
# search.list の別枠日次上限（実測およそ50回/日・16:00 JST境界）を守るため、
# 直近 POOL_TTL_H 時間以内に同じ条件で取った動画IDの一覧は pool.json から再利用する。
# 再生数・前日比は毎回 videos.list(1u) で取り直すので鮮度は落ちない。
# ＝ 夜に手作業でビルドしても翌朝の自動ビルドが検索枠を食い潰さない。
POOL_TTL_H = 12
# 🚨 2026-11-28: 旧 MIN_INTERVAL_H（前回から6時間以内なら何もしない）は廃止。GitHub の cron が6〜7.5時間遅れるため、
#    遅れた1回が当日の唯一の更新になり、朝に開くと昨日の棚だった。今は plan_run()（日付と時刻で
#    フル/ニュースだけ/何もしない を決める）が担う。手動実行(workflow_dispatch)は環境変数 FORCE=1 で必ずフルビルド。
POOL = os.path.join(HERE, 'pool.json')
_last_window = ''       # 直近の theme_videos が実際に使った期間（タブの説明に出す）
_last_mode = ''         # 直近の rank_today が実際に使った並べ方（同上）       # 90日で足りないジャンルを救う2段目。歴代へ飛ぶ前にここを挟む
FALLBACK_MAX = 3        # 期間指定なしでの補完を許す最大テーマ数（検索の日次別枠を守るため）

# ── カテゴリ別「急上昇」で取れる棚は、検索を一切使わずにここから取る ────────────────
# videos.list(chart=mostPopular, videoCategoryId=N) は **1ユニット**で、
# しかも YouTube 自身が判定した「今日の急上昇」がカテゴリ別にそのまま返る。
# search.list(100ユニット + 別枠の日次上限) を置き換えるので、鮮度と節約が同時に達成できる。
# 2026-08-27 実測の公開日: ゲーム[1,1,1,1,2]日前 / ニュース[2,2,5,4,2] / エンタメ[3,5,4,1,1]。
# ⚠️ 旅行(19)は日本リージョンで 404。カテゴリが無い棚は下の検索ルートに残す。
# 値は**リスト**。1カテゴリで足りない棚は複数を束ねる。
# 🚨 2026-08-27 実測（急上昇50件中、16:9カードに載る横動画の数）:
#     エンタメ24=4本 / ペット15=6本 / スポーツ17=4本 / コメディ23=10本 / 映画アニメ1=8本
#     音楽10=30本 / ゲーム20=50本 / ニュース25=38本 / 科学技術28=32本
#   エンタメの急上昇は**大半がShorts**で、そのままだとベスト3すら埋まらない（実際4本になった）。
#   内田さん「エンタメみたいな感じで大丈夫」「Yahooトピックスを参考にするのが一番いい」に沿って、
#   エンタメ=24+23+1（エンタメ＋コメディ＋映画アニメ）で束ねて母数を確保する。
CATEGORY = {
    'news':     ['25'],            # ニュース＆政治（38本＝単独で足りる）
    'ongaku':   ['10'],            # 音楽（30本）
    'game':     ['20'],            # ゲーム（50本）
    'omoshiro': ['23', '1'],       # コメディ＋映画アニメ
    'geinou':   ['24', '23', '1'], # エンタメ＋コメディ＋映画アニメ
    'kawaii':   ['15'],            # ペット＆動物（6本・4位以下は検索で補完）
}
# 'sugoi': ['28','17'] は 2026-09-02 のタブ絞り込みで棚ごと廃止（下の THEMES 参照）
# ⚠️ 2026-08-27 実測で外したもの:
#   'anime': '1'  → 日本の映画＆アニメ急上昇はお笑い動画が大半で、棚と合わなかった
#   'sugoi': '17' → スポーツ急上昇の非Shortsが4本しか無く、ランキング表が埋まらなかった
#   'tabi' : '19' → 日本リージョンでは 404（カテゴリ自体が使えない）
#   いずれも専用の検索語のほうが棚に合う。カテゴリは「合う棚だけ」に使う。
# ── 旬（しゅん）で分ける二層 ─────────────────────────────────────────
# 内田さん指定 2026-08-27:「ニュース・芸能・アイドル・音楽・お金は、今日のやつじゃないと
# 情報として意味がない。おもしろ・びっくり系は毎日違う面白いのが並ぶならそれでいい」。
# ただし「本当に昨日一日だけの集計だと何とも言えない」ので、1〜2日で伸び続けているものは可。
#   → 旬タブ  : 最大14日。急上昇(=数日の勢い)が取れるならそれを最優先
#   → 通常タブ: 最大30日。日替わりで面白いものが並べばよい
HOT_KEYS = {'geinou', 'news', 'ongaku', 'kane'}   # idol は 2026-09-02 にエンタメへ統合
HOT_MAX_AGE = 14

# カテゴリは棚より広い（例: 24=エンタメ には2ch系の語り動画も雑学も入る）。
# そこで、カテゴリで取った「今日の急上昇」から棚に合う語を優先して並べ替える。
# ⚠️ 絞りきらない。合致が少ない日は素のカテゴリ順に戻す＝棚を空にしないことを優先する。
# 🚨 語で絞り込むのをやめた（内田さん指定 2026-08-27）。
#    「アイドル以外は全て入れちゃっていい。Yahooに上がるようなやつだったら全部いい。
#      選定基準はバズってるやつでいい、今日話題の、みたいな。そうすれば窓口が増える」
#    実際、語で絞ったら7本しか残らずスカスカになっていた。カテゴリ急上昇は
#    そのまま「今日話題のもの」なので、**絞らずに全部入れる**のが正しい。
#    タブ間でベスト3が被る件は main() の featured で処理済み。
CATEGORY_EXCLUDE = {}

SHORTS_MAX_SEC = 70     # これ以下は縦動画(Shorts)とみなす。カードが16:9なので絵が崩れる
LONG_MIN_SEC   = 1200   # 作業用BGM等 'long' 相当の下限（20分）
_fallback_used = 0      # 1回のビルド内で使った補完回数
CHANNEL_ID = 'UCGkI3Cpu_a6yvizyqQLbKKA'          # うっちーPとエンタメの世界【大人の秘密基地】
SITE_URL = 'https://fabas-official.github.io/123tube/'

DATA = os.path.join(HERE, 'data.json')
HIST = os.path.join(HERE, 'history.json')
OWNCH = os.path.join(HERE, 'ownch_top.json')
HOF   = os.path.join(HERE, 'hof.json')
INDEX = os.path.join(HERE, 'index.html')
# 量産・AI音声読み上げチャンネルの除外リスト（PMが見つけ次第足す。コードを触らずに済むよう別ファイル）。
# 🚨 お金タブは除外しない（内田さん 2026-09-02「両学長・投資うさぎ・ゆるチャンネルはみんな見たい系」）。
BLOCK = os.path.join(HERE, 'blocklist.json')

# 殿堂入り(歴代再生数トップ)の設定。
# 歴代ランキングは日替わりしないので毎日取り直すのは検索クォータの丸損になる。
#   → キャッシュに置き、1日 HOF_PER_RUN ジャンルずつ「いちばん古いものから」更新する。
#     12ジャンル ÷ 2 = 6日で一周する＝全ジャンルが常に6日以内の鮮度。
#     APIデータの保存は30日以内という規約もこれで満たす。
# 消費は 2ジャンル × 2クエリ × 100u = 400u/日（1日上限10,000のうち4%）。
HOF_PER_RUN = int(os.environ.get('HOF_PER_RUN', '3'))   # 初回の一括投入時だけ環境変数で増やす
HOF_MAX_AGE_DAYS = 7    # 18ジャンル ÷ 3件/日 = 6日で一周。それに合わせた鮮度の上限
HOF_FORCE_AGE = 20      # ここまで古くなったら、検索枠を惜しまず必ず1件は取り直す
SEARCH_SOFT_CAP = 60    # 1回のビルドで殿堂入りに手を出してよい検索回数の上限
_search_calls = 0       # 実際に投げた search.list の回数（クォータ判断はこれで行う）

# (キー, 表示名, [検索語...], 長さ絞り込み, 説明文)
# videoDuration で Shorts を除外している。理由=カードが16:9なので縦動画だと絵が崩れるため。
THEMES = [
    # 🚨 2026-09-02 内田さん承認「プロ目線で毎日見たくなるなら絞れ」で 18本 → 10本 に絞り込んだ。
    #    残す基準: ①日本語の質の高い動画が毎日出る取得元がある ②毎日見る理由がある ③ブランド(心理×お金×音楽)に近い。
    #    廃止: アイドル(→エンタメへ統合) / びっくり(中国叩きAI語り) / 感動(AI朗読) / 旅行(英語vlog) /
    #          すごい(科学＋スポーツの寄せ集め) / 怖い(日替わりが薄い) / 痛い(海外の失敗集) / 作業用BGM(毎日見る棚でない)
    #    弱いタブが並ぶと全体の印象が下がる。強い10本で「毎日見る価値」を作る。
    # ── 1行目: 「今日の話題」系（人・出来事。日替わりがいちばん激しい棚を前に）
    # 🚨 2026-09-02 実測: エンタメ系カテゴリ急上昇(24+23+1)の150本は **横長の動画が0本**（全部縦のショート）。
    #    旧検索語「話題 芸能 エンタメ」も14日で数本しか無く、タブが11本止まり＆31日前の訃報が毎日末尾に残っていた。
    #    「芸能界」は14日で49本(横長)・3日以内10本。「アイドル」は14日で47本(全部2,000回超・41ch)。
    # 🆕 2026-11-28 エンタメ・ニュースは sources.json の公式チャンネルの新着から作る（検索語は殿堂入りの検索にだけ使う。
    #    消さないのは hof_videos() がこの語で歴代を取るため）。説明文は実態に合わせてある。
    ('geinou',   'エンタメ',   ['芸能界', 'アイドル'],                               'medium',
     '芸能・音楽・映画・ドラマの公式ニュースチャンネルから、ここ数日いちばん見られている話題。'),
    ('news',     'ニュース',   ['ニュース 解説 わかりやすい'],                        'medium',
     'テレビ局・新聞社・通信社の公式チャンネルから、いま（この24時間ほど）いちばん見られているニュース。'),
    ('ongaku',   '音楽',       ['MV 新曲 音楽'],                                      'medium',
     'MV・歌ってみた・弾いてみた。耳がよろこぶ棚です。'),
    ('game',     'ゲーム',     ['ゲーム実況 神プレー'],                               'medium',
     '実況・神プレー・やらかし。自分でやらなくても面白いところだけ。'),
    # 🚨 アニメは本編の無断アップが多いジャンル。考察・解説へ寄せた検索語にして、
    #    切り抜き本編が上位に来にくいようにしている（2026-08-27 実測: 50本取れる）。
    ('anime',    'アニメ',     ['アニメ 考察 解説'],                                  'medium',
     '公式PVと、名シーンの考察・解説。本編の無断転載は載せない方針です。'),
    # ── 2行目: 「気分で選ぶ」系（お金と恋愛はうちの本業にいちばん近い棚）
    # 🚨 クエリは広い3語を1本（内田さん指示 2026-08-27「いろいろにするとたくさん使ってしまう」）。
    ('kane',     'お金',       ['お金 投資 節約'],                                   'medium',
     '節約・貯金・借金の話から、株・投資・NISA・iDeCoまで。他人事じゃないお金の話。'),
    # 実測 2026-09-02: 「人間関係 悩み 対処法」だけだと31日で2,000回超が11本。「恋愛」で49本(ABEMA/Netflix級)。
    ('renai',    '恋愛・人間関係', ['人間関係 悩み 対処法', '恋愛'],                  'medium',
     '恋愛と人づきあいの話。うちの本業にいちばん近い棚です。'),
    # 実測 2026-09-02: 「飯テロ グルメ 食べ歩き」は31日で18本止まり。「大食い」で50本(全部2,000回超・29ch)。
    ('meshi',    '飯うま',     ['飯テロ グルメ 食べ歩き', '大食い'],                  'medium',
     '大食い・爆食・グルメ。お腹が空く覚悟のある人だけどうぞ。'),
    # 実測 2026-09-02: 「猫 犬 かわいい」は2,000回未満が12本混ざる。「かわいい 動物」で49本(47本が2,000回超)。
    ('kawaii',   'かわいい',   ['猫 犬 かわいい', 'かわいい 動物'],                   'medium',
     '犬・猫・赤ちゃん。無心で観たい時のための棚です。'),
    # 実測 2026-09-02: 「爆笑 ドッキリ」は31日で日本語の横長が5本しか無かった（海外の funny moments が大半）。
    #    「ドッキリ」1語で46本(全部2,000回超・34ch・東海オンエア/QuizKnock級)。カタカナ語なので外国語が混ざらない。
    ('omoshiro', 'おもしろ',   ['ドッキリ'],                                          'medium',
     '爆笑・ドッキリ・珍事件。何も考えずに笑いたい日に。'),
]

# ── 新着だけを取りにいく追い検索（2026-10-09 新設） ────────────────────────
# 棚キー → [(検索語, 長さ, 窓の日数), ...]。上の THEMES の検索に**足して**投げ、候補を混ぜる。
# 🚨 なぜ要るか: THEMES の検索は「直近31日(旬14日)の再生数順で上位50本」。この並びは古い動画ほど
#    有利なので、候補の顔ぶれが1日に数本しか変わらない（実測 9/26〜10/9: アニメ 2〜9本/日・
#    お金 0〜7本/日）。候補が同じなら、並べ方をどう工夫しても棚は同じになる。
#    窓を短くした検索を別に足せば「新しい動画だけの上位50本」が取れる。
# 2026-10-09 実測（視聴可・横長・かな有り・2,000回以上で残った本数／うちその朝の候補に無かった本数）:
#    投資 3日=36/36 ・ 節約 貯金 7日=39/36 ・ アニメ PV 7日=36/36 ・ 恋愛 7日=45/39 ・
#    大食い 7日=39/34 ・ 保護猫 7日=49/— ・ ドッキリ 7日=23/15
#    元の検索語を短い窓で投げても駄目だった: お金 投資 節約 3日=0本 ・ アニメ 考察 解説 7日=8本。
#    不採用: お金 3日（ゲームの金策・霊能・政治が混ざる）/ アニメ 3日（子ども向けの公式本編とコント）/
#            アニメ 感想・アニメ 反応集（煽りの強い題名が上位を占める）/ かわいい 動物 7日（かな有りが3本）/
#            猫 7日（50本取れるが、棚に並べたら20本中7本が猫の動画でなかった: 猫ミームの歴史語り・
#            VRゲーム・歌ってみた・ニュース。保護猫 は上位22本が全部猫の動画だった）
# THEMES 側の語は変えていない（殿堂入りの検索にも使っているので、そちらを巻き込まないため）。
# 検索は1日+7回（1回100ユニット）。1ビルドは JP 18回＋殿堂入り＋EN 8回（うち新着4回・FRESH_EN）で、9/2 に 62回/日 を投げて
# 429 が出なかった範囲に収まる。新着が取れなかった日は元の候補だけで棚を作る（棚は落とさない）。
FRESH = {
    'kane':     [('投資', 'medium', 3), ('節約 貯金', 'medium', 7)],
    'anime':    [('アニメ PV', 'any', 7)],
    'renai':    [('恋愛', 'medium', 7)],
    'meshi':    [('大食い', 'medium', 7)],
    'kawaii':   [('保護猫', 'medium', 7)],
    'omoshiro': [('ドッキリ', 'medium', 7)],
}
# 新着の検索だけで見つかった動画を、その棚に何本まで並べるか（載っていない棚は制限なし）。
# 2026-10-09 実測: アニメは制限なしだと20本全部が公式PV・ノンクレジットOPになり、考察・解説が
# 1本しか残らなかった（公式PVは再生数の桁が違うので、伸び順では必ず勝つ）。棚の説明は
# 「公式PVと、名シーンの考察・解説」なので半分ずつにする。他の棚は元の検索と新着が同じ種類の
# 動画なので制限しない（制限すると古い動画が戻ってくるだけ）。
FRESH_MAX = {'anime': 10}
# 🆕 2026-11-28 棚ごとに題名で外す型。恋愛・人間関係は「うちの本業にいちばん近い棚」だが、公開中の20本のうち8本、
#    ベスト3のうち2本が「【漫画】温泉旅館を経営する俺→銀行マンに…」型の量産の漫画動画で、恋愛や人づきあいの話ではなかった
#    （検索語「恋愛」にチャンネル名「恋愛漫画」で当たる）。人が話している動画・番組・対談を残す。
THEME_TITLE_NG = {'renai': (u'【漫画】', u'【恋愛漫画】', u'【マンガ】', u'【スカッと', u'漫画動画')}
_fresh_only = {}        # 棚キー → 今回のビルドで「新着の検索だけ」で見つかった動画ID

# タブのボタンでだけ使う短い呼び名。7個×2段に収めるための措置で、
# 見出し・説明文では正式名称（THEMES の表示名）をそのまま使う。
SHORT_LABEL = {'renai': '恋愛'}

OWN_KEY, OWN_LABEL = 'ucchii', 'うっちーPの歌'
OWN_NOTE = 'このサイトを作っている人が書いた歌です。作詞はぜんぶ本人。'

# 各タブの先頭に固定表示する「まず観る1本」。再生数ランキングとは切り離して置く＝
# ランキングの数値を偽らずに、入口となる動画を確実に見せるための枠。
# ucchii: Fabasの誕生秘話＋ベスト曲を6分31秒にまとめた公式ダイジェスト（内田さん指定 2026-08-26）
PINNED = {
    'ucchii': {
        'videoId': 'cWzRARpo7nQ',
        'lead': 'まずはこの1本',
        'note': 'Fabasの成り立ちと代表曲が、6分半で全部わかります。ここから聴き始めるのがいちばん早いです。',
    },
}
# 「歌」判定に使う語。うっちーPの楽曲は「作詞：うっちー」表記が定型なのでこれを主軸にする。
SONG_HINT = ('作詞', 'Fabas', 'ファバス', 'オリジナル曲', 'MV', 'ミュージックビデオ', 'のうた', 'の歌')


# ==================================================================
# 🇺🇸 英語版「Japan Buzz」（2026-09-03 内田さん決裁 §8・memory
#     project_123tube_youtube_matome_site_2026-08-26.md「🇺🇸 英語版」節が正典）
# 日本版の下は一切変更しない。ここから下は EN 専用の定数・関数だけを追加する。
# ==================================================================

# 検索語は実測してから決定（2026-09-03・scratchpad measure_en.py / measure_en2.py・
# regionCode=US, relevanceLanguage=en, videoDuration=medium, 31日窓, search.list 11回消費）。
#   anime review     : 50本中 views>=2000 50本／ベトナム語reaction+雑多チャンネルが多く弱い
#   anime explained  : 50本中 インド系Hindi/Urdu解説chが上位(Anime oi 11/50等)＝要blocklist・不採用
#   anime edit       : 横長50本・CJK0本だが「編集チュートリアル」「無関係な曲のedit」が3〜4割混入→不採用
#   anime music video: 同系統だがMarilyn Manson等の完全無関係MVまで混入→不採用
#   anime amv edit   : 50本中 CJK後49本。Bleach/Demon Slayer/Black Clover/One Piece/Naruto等の
#                       実在アニメAMVが大半（r/anime・TikTok編集文化と直結）。混入は数チャンネルのみ→採用
#                       （混入した数チャンネルは en/blocklist.json へ・2026-09-03実測 scratchpad測定済）
#   japan travel vlog: 50本中 横長50本・実在の日本旅行vlogチャンネル中心→採用
#   tokyo food        : 話題が拡散しすぎ(韓国食べ歩き等混入)のため不採用
#   japan street food : 「Mumbai STREET Food Challenge」等 日本と無関係な動画が上位→不採用
#   japan food tour   : views>=2000 31本・実在の日本フードvlogチャンネル中心→採用
#   japanese cat      : views>=2000 31本・実在の猫チャンネル中心→採用
# CATEGORY(mostPopularカテゴリ急上昇)はEN版では使わない＝9/2実測で対象カテゴリの横長動画が0本だったため
# （memory 該当節「エンタメ24・コメディ23・映画1・ペット15・スポーツ17・科学28・HowTo26 は0本」）。
# 4タブとも search ベース(theme_videos)・NORMAL_TIERS(7/14/30日)・FILL_DAYS(31日)・
# FILL_MIN_VIEWS(2000)・pool.json(12h再利用)・縦動画除外・streak連続居座り防止は日本版と完全に同じ仕組みを流用する。
THEMES_EN = [
    # 2026-10-09: 説明文に公式の予告を足した（新着の検索 FRESH_EN で予告が並ぶようになったため。棚の中身と説明を揃える）。
    ('anime', 'Anime', ['anime amv edit'], 'medium',
     # 2026-11-28: 公式チャンネルの新着だけで埋める形にしたので、説明も中身に合わせた（「ファンの編集」と
     # 書いたまま公式だけが並ぶと、説明と棚が食い違う）。
     "Fresh trailers and clips straight from the official channels — Crunchyroll, Netflix Anime, Aniplex, TOHO "
     "and more. What's airing now and what's coming next. No full-episode reposts."),
    # 🆕 2026-11-28 ニュースと音楽の棚を新設（検索語は無い。ニュースは en/sources.json の英語ニュース局の新着・
    #    音楽は日本の音楽カテゴリの急上昇）。Anime が先頭・既定タブのまま、その次に置く。
    ('jpnews', 'Japan News', None, None,
     "Japan's news in English, straight from NHK WORLD-JAPAN, Nippon TV, The Japan Times and other newsrooms — "
     "the most-watched uploads of the last day or two."),
    # 2026-11-29: 並びを「YouTube の急上昇の並び」から「公開からの時間あたりの再生数」（ここ数日の曲だけ）へ変えたので説明も合わせた
    ('jmusic', 'J-Music', None, None,
     "What Japan is listening to right now: the Japanese music trending chart plus fresh uploads from major labels "
     "and THE FIRST TAKE — only songs from the last few days, fastest-rising first."),
    ('travel', 'Travel', ['japan travel vlog'], 'medium',
     'Real trips, real reactions — what it actually looks like to travel Japan right now.'),
    ('food', 'Food', ['japan food tour'], 'medium',
     'Ramen, street food, and everything worth queueing for.'),
    # 2026-10-09: 題名が日本語の動画も並ぶようになったので、説明文にそのことを書いた（EN_CJK_TITLE_OK の注記）。
    ('cute', 'Cute', ['japanese cat'], 'medium',
     'Cats (and the occasional very good dog), mostly from Japanese homes and rescues. '
     'Many titles are in Japanese — no translation needed.'),
]
# 除外リストはJP版と同じ完全一致方式で en/blocklist.json を別に育てる（2026-09-03 種を投入）。
# 「Trending in Japan」枠は trending(region='JP') を直接使うので theme_videos を通らず、
# filter_lang() の対象にもならない（翻訳しない方針＝日本語タイトルのまま出す）。
#
# 🚨 2026-09-03 実測で判明: order=viewCount の緩い一致で「Travel」「Food」に日本と無関係な動画
# （ロシア・カザン/台湾/韓国/カタールの旅行食べ歩き等）が混ざった。JP版のかなフィルタと同じ発想で、
# タイトル or チャンネル名に japan/tokyo/kyoto/osaka のいずれかを含む動画だけに絞る（main_en()側で適用）。
# 「Anime」も同様に、編集チュートリアルや無関係な楽曲マッシュアップが「AMV」タグ経由で混ざるため、
# タイトルに anime/amv のいずれかを含むものだけに絞る（Bleach/Demon Slayer等の作品名だけのAMVタイトルは
# 通常「AMV」を明記するので実害は小さい。取りこぼしは許容し、消すのではなく1件ずつ blocklist で対処する）。
# 2026-10-09: Anime に予告の語を足した。公式の予告は題名に anime と書かない
# （例「Dragon Ball Super: Beerus | Official Trailer | Crunchyroll」）ので、足さないと新着の検索の26本が9本に減る。
# 「trailer」1語にしなかったのは、ゲーム・ディズニー・ファン作の「Teaser Trailer Concept」まで通るため。
TOPIC_KEYWORDS_EN = {'anime':  ('anime', 'amv', 'official trailer', 'official teaser', 'crunchyroll', 'aniplex'),
                     'travel': ('japan', 'tokyo', 'kyoto', 'osaka'),
                     'food':   ('japan', 'tokyo', 'kyoto', 'osaka')}
# 🆕 2026-10-09: 話題の決まりを2つ足した。新着の検索で入ってくる候補を棚に合わせるためで、元の候補にも同じく掛ける。
#   Food は「上の地名の語 かつ 食べ物の語」。japan food 直近7日の上位20本には新幹線・ゆず村・戦史・朝の習慣・
#   旅行の日記が8本混ざっていた。食べ物の語を求めると 30本→18本（食の動画11本・食事の出てくる暮らしの日記6本・
#   戦史1本＝en/blocklist.json へ）。朝の候補は 29本→24本。語は単語の頭と尻で照合する（eat が great に当たらないように）。
#   Anime は題名の除外語。編集チュートリアル（修正リスト 2026-09-05 の B-1）・リアクション・ゲーム内の「anime」を外す。
#   朝の候補は下の言語の決まりと合わせて 31本→17本（他の言語14本・チュートリアル等4本）。
TOPIC_REQUIRE_EN = {'food': re.compile(
    r'\b(?:food|foodie|ramen|sushi|sashimi|udon|soba|noodle|curry|izakaya|wagyu|bento|yakiniku|yakitori|tempura|'
    r'tonkatsu|katsu|gyoza|takoyaki|okonomiyaki|onigiri|donburi|omurice|matcha|mochi|eat|ate|restaurant|chef|cook|'
    r'kitchen|meal|dish|feast|buffet|bakery|dessert|sweet|snack|sandwich|burger|pizza|konbini|convenience store|'
    r'breakfast|lunch|dinner|cafe|market|delicious|tasty|taste|chicken|beef|pork|seafood|crab)(?:s|es|ing|ed)?\b'),
    # Cute は猫・犬の語が題名かチャンネル名にあること（2026-10-09）。japanese cat の候補には
    # 「日本のひとり暮らし」「おばあちゃんの夕食」のような動物の出ない動画が混ざる（修正リスト 2026-09-05 の A-3）。
    # 保護猫 直近7日の候補では 48本→46本（落ちたのはヘビの動画など）。
    'cute': re.compile(r'(?:\b(?:cat|cats|kitten|kittens|kitty|dog|dogs|puppy|puppies|shiba|akita|neko)\b|'
                       r'猫|ねこ|ネコ|にゃん|ニャン|犬|いぬ|イヌ|わんこ|ワンコ|柴|子猫|仔猫|子犬)')}
#   react は reaction / reacts / REACT をまとめて拾う（作り直した棚に「AMV NOOBS REACT to …」が14位で出た）。
#   Cute は、猫の名前が題名に入っているだけの動画を外す（作り直した棚の15〜18位に、アニメの猫キャラの声優比べ2本と
#   ゲーム内に作った猫カフェ1本が出た。修正リスト 2026-09-05 の A-3 と同じ種類）。
# 🆕 2026-11-28 Anime: ファン作・ゲーム・中国アニメ・TikTok・編集チュートリアルを題名で外す語を足した（公開中の Anime に
#    ファンメイド・Robloxのゲーム予告・中国アニメ・編集チュートリアルが混ざっていた）。
#    Travel: 他の言語の印（#india / hindi / tamil / telugu / pinoy / ofw など）。公開中の Travel は1位がヒンディー語のvlogだった。
TOPIC_EXCLUDE_EN = {'anime': ('tutorial', 'react', 'roblox', 'fortnite', 'fanmade', 'fan made', 'fan-made',
                              'gameplay', 'donghua', 'tiktok', 'tik tok', 'compilation', 'how to'),
                    'travel': ('#india', 'hindi', 'tamil', 'telugu', 'pinoy', 'ofw', 'vlog in'),
                    'cute':  ('voice actor', 'seiyuu', 'toca boca')}
# 🆕 2026-11-28 Travel / Food の検索候補は再生5,000回以上だけ（公開中の Travel に再生2千〜4千回の vlog が並んでいた）。
#    信頼できる作り手の新着(en/sources.json)は別の下限（その設定の min_views）で選ぶ。
EN_SEARCH_MIN_VIEWS = {'travel': 5000, 'food': 5000}
# 🆕 Food は、日本以外の街が主題の動画（題名に他国の地名があり、日本の語が無い）を外す。
FOOD_OTHER_PLACES = re.compile(r'ho chi minh|saigon|hanoi|vietnam|bangkok|thailand|seoul|korea|busan|taiwan|taipei|'
                               r'hong kong|singapore|bali|indonesia|manila|philippines|india|mumbai|delhi|istanbul|'
                               r'turkey|london|paris|new york|mexico|china|beijing|shanghai', re.I)
# 「japanese」は入れない（2026-11-28 PM検証）: 「Ho Chi Minh City's Bar Scene: Vietnamese Food Over Japanese Charcoal」
# のように、他国の街が主題で日本は炭の形容だけ、という動画が通っていた。国名か日本の地名がある時だけ残す
# （「Japan's Popular Beef Bowl Chain Opens in Singapore」は japan があるので残る）。
FOOD_JAPAN_WORDS = re.compile(r'\bjapan\b|japan[\'’]s|tokyo|osaka|kyoto|nagoya|hokkaido|fukuoka|okinawa|\bnara\b|hiroshima|'
                              r'sapporo|kobe|yokohama', re.I)

# ── 英語版: 他の言語の動画を外す（2026-10-09 追加） ─────────────────────────────
# 題名がローマ字でも中身はヒンディー語・スペイン語、という動画は題名の文字種では見分けられない
# （2026-09-05 の点検で Travel 20本中9〜10本がインド系だった。outputs/pm/japan_buzz_fix_list_2026-09-05.md の A-2）。
# videos.list の snippet.defaultAudioLanguage（音声）と defaultLanguage（題名）を読む。hydrate() がすでに取っている
# part=snippet の中にあるので追加の消費は無い。2026-10-09 実測（直近7日の候補・2,000回以上）:
#    japan travel vlog 37本中 hi6・ur2・id1・te1・th1・bn1 ／ amv 29本中 es系9・vi1・de1・hu1 ／
#    japan food 30本中 zh1・es1・te1・hi1
# 🚨 「英語だけ残す」にはしない。公式の予告もAMVも音声は日本語で（anime official trailer 26本中 ja16本）、
#    日本の暮らしの動画にも ja がある。残すのは 英語・日本語・言語なし(zxx)・不明(und) と、**申告が無い動画**。
#    どちらかの欄に他の言語が書いてある時だけ外す（証拠がある時だけ弾く＝ unplayable() と同じ考え方）。
#    申告は英語なのに中身がタガログ語、という動画は残る（見つけたら en/blocklist.json へ）。
EN_LANG_OK = ('en', 'ja', 'zxx', 'und')
# 申告が無くても、題名に言語の名前が書いてあれば外す（作り直した Anime の8位に「GOKU VS FRIEZA FIGHT IN HINDI」が
# 申告なしで出た）。2026-10-09 の候補143本で当たったのはこの1本だけ＝巻き添えは0本だった。
EN_LANG_WORDS = re.compile(r'\b(?:hindi|urdu|tamil|telugu|bangla|bengali|tagalog|espa[nñ]ol|portugu[eê]s|'
                           r'sub indo|vietsub)\b', re.I)

# ── 英語版: 題名に日本語があっても外さない棚（2026-10-09 追加） ─────────────────────
# 英語版は「Trending in Japan 以外のタブに日本語・韓国語の題名を出さない」決まり（2026-09-03 内田さん決裁）で、
# filter_lang() が題名にかな・漢字・ハングルのある動画を外している。Cute はこの決まりのままでは棚が作れなかった:
#   英語の題名で・日本の・猫や犬の・2,000回以上の動画は直近7日で3本前後、31日でも11本（表示11本・新顔1本/日）。
#   一方、日本の猫・犬の動画はほとんどが日本語の題名（shiba inu 直近7日は50本中44本が日本語の題名）。
# 2026-10-09 にPMが「Cute だけ日本語の題名の動画も出す」を勧め、内田さんの返事は「GO」（14:32）。
# 猫の動画は題名が読めなくても伝わる（Trending in Japan を日本語のまま出しているのと同じ理由）。
# 外すのをやめるのは Cute だけ。他の言語の申告で外す決まり（EN_LANG_OK）は Cute にもそのまま掛かる。
EN_CJK_TITLE_OK = {'cute'}

# ── 英語版の「新着だけ」の追い検索（2026-10-09 追加。仕組みと理由は上の FRESH の注記と同じ） ──────────
# 🚨 英語版も同じ病気だった。2026-10-09 朝の候補（直近31日・再生数順の上位50本）を絞り込んだ後の実測:
#      Anime 31本（公開3日以内0本・7日以内2本・中央値24日）／ Travel 40本（1本・7本・19日）／
#      Food 29本（2本・7本・16日）／ Cute 11本（1本・4本・15日）
#    10/8→10/9 の新顔は Anime 2・Travel 3・Food 2・Cute 1本、Anime のベスト3は公開27日前だった。
# 実測（US・en・直近7日。視聴可・横長・上の決まりを全部掛けて2,000回以上で残った本数／うち朝の候補に無かった本数）:
#    anime official trailer(any) 26/26 ・ japan travel vlog 25/20 ・ japan food 18/16
#    3日の窓は弱かった: japan travel vlog 3日=4本（3日では2,000回に届かない）／ japan food 3日=16本だが
#    「日本の台所の習慣7つ」型の量産動画が4本 ／ anime official trailer 3日=23本だが末尾がファン作の偽予告。
# 不採用（上位20本の題名を読んで決めた。本数だけなら足りる語もある）:
#    anime amv edit 7日=4本（元の語は短い窓で死ぬ。うち2本は編集チュートリアル）
#    amv 7日=29本だが上位20本中 スペイン語9・ロシア語1・ベトナム語1・ドイツ語の戦車ゲーム1・チュートリアル2
#    anime amv(any) 7日=3本（50本中47本が縦のショート）
#    anime trailer(any) 7日=ゲーム・ディズニー・海外アニメの予告が混ざる
#    crunchyroll(any) 7日=34本だが同じ予告の各国版（スペイン語・ポルトガル語・インド）で埋まる
#    japan travel 7日=紙工作ASMR・「2026年の未来技術」型が混ざる
#    japan vlog 7日=インドのアニメ祭・タガログ語・暮らしの日記が上位
#    japan food tour 7日=5本 ／ japanese street food 7日=7本 ／ japan street food 7日=6本 ／
#    japan ramen 7日=10本（うち食の動画5本）／ tokyo food 7日=29本だが上位20本中12本が暮らしの日記・家計の話
#    japanese cat 7日=5本 ／ cats in japan 7日=3本 ／ shiba inu 7日=6本が全部暗号資産 ／
#    japan cat|kitten|dog|puppy|shiba 7日=6本（猫の動画は1本）
# 🐱 Cute は英語の語では新着が取れない（上の4語。英語の題名で・日本の・猫や犬の・2,000回以上の動画が
#    7日で3本前後しか無い）。同日午後、題名の日本語を外さない棚にしたうえで（EN_CJK_TITLE_OK）日本語の語を測った:
#      保護猫 7日=46本（うち題名が日本語45本・公開3日以内12本・1日あたり再生数の上位22本が全部猫の動画）→ 採用
#      shiba inu 7日=41本（題名が日本語39本・上位22本が全部犬）だが、英語の題名の暗号資産の動画が6本混ざり、
#      題名の語では外しきれない（「SHIBA INU WILL ROCKET UP…」）→ 不採用。犬は元の候補に出た時だけ並ぶ。
#    保護猫 は日本語版の「かわいい」の新着と同じ語だが、地域と言語の指定が違うので結果は別に取る（+1回）。
# 検索は1日+4回（EN 計8回）。新着が取れなかった日は元の候補だけで棚を作る（fresh_ids は例外を上げない）。
FRESH_EN = {
    'anime':  [('anime official trailer', 'any', 7)],
    'travel': [('japan travel vlog', 'medium', 7)],
    'food':   [('japan food', 'medium', 7)],
    'cute':   [('保護猫', 'medium', 7)],
}
# 公式の予告は再生数の桁が違う（実測の1位は273万回。ファンのAMVは数千〜数万回）ので、制限しないと棚の大半が
# 予告になる。棚の説明は「公式の予告と、ファンのAMV」なので半分ずつ（JP版アニメの FRESH_MAX と同じ理由・同じ本数）。
# Cute は14本まで。制限しないと20本全部が日本語の題名の新着になる（1日あたりの再生数が1桁多い）。
# 英語の題名の日本の猫動画（NHK WORLD の「A Cat's-Eye View of Japan」など）は本数こそ少ないが英語版の看板に
# いちばん合うので、6本ぶんの席を残す。
FRESH_MAX_EN = {'anime': 10, 'cute': 14}
# 🆕 2026-11-29 Travel / Food は公開から7日(168時間)より古い動画を棚に出さない（内田さん 2026-11-28「その日のやつを」
#    「自分が毎日使いたくなるように」）。11/29 朝の公開面は Travel 20本中5本・Food 5本しか新顔が無く、Food の15位は公開30日前だった。
#    検索の回数は変えない（31日の検索と7日の新着の検索はそのまま投げ、並べる前に7日で切るだけ）。
#    7日以内で20本に届かない日は、古い動画で埋めずに少ない本数のまま出す（本数はログに出す）。
#    ベスト3は3日以内→7日以内の順に選ぶ（EN_TIERS）。
EN_MAX_AGE_H = {'travel': 168, 'food': 168}
EN_TIERS = {'travel': (3, 7), 'food': (3, 7)}


def on_topic_en(key, v):
    """英語版の検索候補がその棚の話題に合うか。決まりは TOPIC_KEYWORDS_EN / TOPIC_REQUIRE_EN / TOPIC_EXCLUDE_EN。
    どれも載っていない棚は全部通す。"""
    text = (v.get('title', '') + ' ' + v.get('channelTitle', '')).lower()
    kw = TOPIC_KEYWORDS_EN.get(key)
    if kw and not any(w in text for w in kw):
        return False
    rx = TOPIC_REQUIRE_EN.get(key)
    if rx and not rx.search(text):
        return False
    ng = TOPIC_EXCLUDE_EN.get(key)
    if ng and any(w in v.get('title', '').lower() for w in ng):
        return False
    if key == 'food':
        t = v.get('title', '')
        if FOOD_OTHER_PLACES.search(t) and not FOOD_JAPAN_WORDS.search(t):
            return False
    return True
PINNED_EN = {
    'ucchii': {
        'videoId': 'cWzRARpo7nQ',
        'lead': 'Start here',
        'note': 'The Fabas origin story and our best tracks, in one 6-and-a-half-minute video. '
                'The fastest way in — even if you don’t read Japanese.',
    },
}
OWN_LABEL_EN = "Ucchii-P's Songs"
OWN_NOTE_EN = 'Songs written and produced by the person who built this site. Every lyric is self-written.'


def configure_edition(edition):
    """'en' を渡した時だけ、下のグローバルをまとめて英語版「Japan Buzz」用に書き換える。
    'jp'（既定・呼ばない場合も同じ）なら何もしない＝日本版の挙動は1ミリも変わらない。
    これが日本版とEN版を分ける**唯一**の分岐点（2026-09-03）。
    """
    global EDITION, REGION, LANG, DATA, HIST, HOF, INDEX, POOL, BLOCK, SITE_URL
    global THEMES, CATEGORY, HOT_KEYS, PINNED, OWN_LABEL, OWN_NOTE, SHORT_LABEL
    global TEMPLATE_FILE, SITEMAP, FRESH, FRESH_MAX, SOURCES, NEWS_KEYS, _sources
    if edition != 'en':
        EDITION = 'jp'
        return
    EDITION = 'en'
    REGION = 'US'                              # 対象は英語圏全体。取得は region=US を継続（§8②）
    LANG = 'en'
    out_dir = os.path.join(HERE, 'en')
    os.makedirs(out_dir, exist_ok=True)
    DATA = os.path.join(out_dir, 'data.json')
    HIST = os.path.join(out_dir, 'history.json')
    # OWNCH（うっちーPチャンネルの走査キャッシュ）は書き換えない＝JP版と共有。
    # 同じチャンネル・同じ曲で言語非依存のため、250uの再走査を二重に払わない。
    HOF = os.path.join(out_dir, 'hof.json')     # 未使用（EN版に殿堂入りタブは無い。§3設計）
    INDEX = os.path.join(out_dir, 'index.html')
    POOL = os.path.join(out_dir, 'pool.json')
    BLOCK = os.path.join(out_dir, 'blocklist.json')
    SITEMAP = os.path.join(out_dir, 'sitemap.xml')
    SITE_URL = 'https://fabas-official.github.io/123tube/en/'
    SOURCES = os.path.join(out_dir, 'sources.json')   # 英語版の発信元（ニュース局・アニメ公式・旅行/食の作り手）
    _sources = None
    NEWS_KEYS = ('jpnews',)                            # ニュースだけの更新で取り直す棚
    TEMPLATE_FILE = os.path.join(HERE, 'template_en.html')
    THEMES = THEMES_EN
    CATEGORY = {}                               # EN版はカテゴリ急上昇を使わない（実測で横長0本のため）
    HOT_KEYS = set()                            # EN版に旬タブの区別は無い（全タブ NORMAL_TIERS）
    # 新着の追い検索は英語版用の語に差し替える（2026-10-09）。棚キー anime がJP版と同名なので、
    # JP版の FRESH / FRESH_MAX をそのまま使うと日本語の語で検索してしまう。必ず両方とも置き換える。
    FRESH = FRESH_EN
    FRESH_MAX = FRESH_MAX_EN
    PINNED = PINNED_EN
    OWN_LABEL = OWN_LABEL_EN
    OWN_NOTE = OWN_NOTE_EN
    SHORT_LABEL = {}


# ---------------------------------------------------------------- API

def api(path, params):
    """Data API v3 をAPIキーで叩く。失敗はレスポンス本文ごと例外に載せる（silent fail防止）。"""
    p = dict(params)
    p['key'] = API_KEY
    url = 'https://www.googleapis.com/youtube/v3/' + path + '?' + urllib.parse.urlencode(p)
    try:
        with urllib.request.urlopen(url, timeout=45) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError('%s %s: %s' % (path, e.code, e.read().decode('utf-8', 'ignore')[:300]))


def parse_dur(iso):
    """ISO8601(PT1H2M3S) -> 1:02:03。不正値でも落とさない。"""
    m = re.match(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', iso or '')
    if not m:
        return ''
    h, mi, s = (int(x) if x else 0 for x in m.groups())
    return '%d:%02d:%02d' % (h, mi, s) if h else '%d:%02d' % (mi, s)


def dur_seconds(iso):
    """ISO8601(PT1H2M3S) -> 秒。読めなければ 0（=不明扱いで弾かない）。"""
    m = re.match(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', iso or '')
    if not m:
        return 0
    h, mi, sec = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + sec


def age_days(v):
    """公開からの日数。日付が読めない動画は 10**6 を返して「古い側」に寄せる
    （読めないものを新しい扱いにすると、上の段に紛れ込むのを止められないため）。"""
    try:
        y, m, d = [int(x) for x in v.get('publishedAt', '').split('-')]
        return (datetime.date.today() - datetime.date(y, m, d)).days
    except Exception:
        return 10 ** 6


def unplayable(it):
    """日本の閲覧者が「この動画は利用できません」に当たる動画を弾く。理由文字列 or None を返す。

    削除・非公開になった動画は videos.list のレスポンスから消えるので自動で落ちる。
    ここで見るのは **消えないのに日本では見られない** ケース（2026-08-26 内田さん指摘で追加）。

    ⚠️ 判定は「明確な証拠があるときだけ弾く」設計にしている。
       フィールドが欠けているだけで弾くと、API仕様変更でランキングが空になり
       main() の部分失敗ガードに引っかかってサイトが更新されなくなる（＝守りすぎて壊す）。
    """
    stat = it.get('status', {})
    if stat.get('privacyStatus') == 'private':
        return 'private'
    if stat.get('uploadStatus') in ('rejected', 'failed', 'deleted'):
        return 'upload:' + stat['uploadStatus']

    cd = it.get('contentDetails', {})
    # 年齢制限はログインの壁が出て、そのままでは観られない
    if cd.get('contentRating', {}).get('ytRating') == 'ytAgeRestricted':
        return 'age-restricted'

    rr = cd.get('regionRestriction', {})
    if REGION in (rr.get('blocked') or []):
        return 'blocked:' + REGION
    allowed = rr.get('allowed')
    if allowed is not None and REGION not in allowed:
        return 'not-allowed:' + REGION
    return None


def landscape(it):
    """横長なら True、縦(ショート)なら False、判定材料が無ければ None。

    player.embedWidth / embedHeight は videos.list に maxHeight を付けた時だけ返る公式の値。
    横長は 1080x720、縦は 405x720、正方形は 720x720（2026-09-02 実測）。正方形も
    16:9 のカードでは左右が空くので横長扱いにしない。
    """
    pl = it.get('player') or {}
    try:
        w, h = int(pl.get('embedWidth') or 0), int(pl.get('embedHeight') or 0)
    except (TypeError, ValueError):
        return None
    if not w or not h:
        return None
    return w > h


_block = None           # blocklist.json の中身（正規化済み・起動時に1回だけ読む）


def norm_ch(s):
    """チャンネル名の照合用。記号・空白・絵文字を落として小文字に（「🇯🇵 JP Pulse」→「jppulse」）。"""
    return ''.join(ch for ch in (s or '').lower() if ch.isalnum())


def blocked_channel(name):
    """blocklist.json の channels に載っているチャンネルなら True（2026-09-02 内田さん承認）。

    対象は「AI音声でニュース風に読み上げるだけの量産チャンネル」。実際に再生されている有名どころは載せない。
    照合は**完全一致**（正規化後）。部分一致にすると「日本ニュース」で日テレNEWSまで消える。
    """
    global _block
    if _block is None:
        b = read_json(BLOCK, {})
        _block = set(norm_ch(x) for x in (b.get('channels') or []) if x)
    return norm_ch(name) in _block


def hydrate(ids, drop_vertical=True):
    """IDリスト -> 実統計付きデータ。videos.list は50件までなので分割して呼ぶ。

    videos.list のクォータは part の数に関係なく 1ユニット固定なので、
    status や player を足しても消費は増えない。

    🚨 縦動画(ショート)の判定は **長さではなく縦横比** で行う（2026-09-02）。
       ショートは今は3分まで作れるので「70秒以下」の判定では 2〜3分の縦動画が素通りし、
       エンタメのベスト3が全部縦動画（16:9カードで上下が切れる）になっていた。
       ⚠️ 値が返らない動画は弾かない（証拠がある時だけ弾く＝守りすぎて棚を空にしない）。
       うっちーPの歌と固定枠は drop_vertical=False（自分の動画は縦でも載せる）。
    """
    out, dropped = [], []
    for i in range(0, len(ids), 50):
        v = api('videos', {'part': 'snippet,statistics,contentDetails,status,player',
                           'id': ','.join(ids[i:i + 50]), 'maxResults': 50, 'maxHeight': 720})
        for it in v.get('items', []):
            st = it.get('statistics', {})
            if 'viewCount' not in st:          # 再生数非公開はランキングに載せられない
                continue
            why = unplayable(it)
            if why:                            # 観られない動画は載せない＝下位が自動で繰り上がる
                dropped.append(why)
                continue
            land = landscape(it)
            if drop_vertical and land is False:
                dropped.append('vertical')     # 縦動画はカードに合わないので載せない
                continue
            sn = it['snippet']
            if blocked_channel(sn.get('channelTitle', '')):
                dropped.append('blocklist')    # 量産・AI読み上げチャンネルは載せない
                continue
            th = sn.get('thumbnails', {})
            out.append({
                'videoId': it['id'], 'title': sn.get('title', ''),
                'channelTitle': sn.get('channelTitle', ''),
                'publishedAt': sn.get('publishedAt', '')[:10],
                # 🆕 2026-11-28 公開の完全な時刻(UTC・ISO8601)。publishedAt は日付だけなので「公開から3日」が
                #    作った時点の日数に丸められてしまう。ニュースの棚は時間で並べるのでこちらを使う。
                'pubTs': sn.get('publishedAt', ''),
                'views': int(st['viewCount']),
                'comments': int(st.get('commentCount', 0)),
                'duration': parse_dur(it.get('contentDetails', {}).get('duration', '')),
                # 秒数も持つ。カテゴリ別急上昇には videoDuration の絞り込みが無いので、
                # Shorts(縦動画)をここで弾くために使う。
                '_secs': dur_seconds(it.get('contentDetails', {}).get('duration', '')),
                'landscape': land,             # True=横長 / False=縦 / None=判定不能
                'thumb': (th.get('medium') or th.get('high') or th.get('default') or {}).get('url', ''),
            })
            if sn.get('liveBroadcastContent') in ('live', 'upcoming'):
                # 配信中・配信予定のライブ。チャンネルの新着から作る棚では載せない（再生数が育つ前の数字になる）。
                # 普通の動画には何も足さない＝台帳(data.json)を太らせない。
                out[-1]['live'] = sn['liveBroadcastContent']
            if EDITION == 'en':
                # 英語版だけ、言語の申告を持たせる（filter_lang が読む。理由は EN_LANG_OK の注記）。
                # 日本語版の台帳(data.json)には1文字も足さない。
                out[-1]['alang'] = sn.get('defaultAudioLanguage') or ''
                out[-1]['tlang'] = sn.get('defaultLanguage') or ''
    if dropped:
        # 握り潰さず必ず出す（最上位ルール(-0.4)「判定より先に数を出す」と同じ思想）
        print('   └ 除外 %d件: %s' % (len(dropped), ', '.join(sorted(set(dropped)))))
    return out


def spread_top3(vids):
    """ベスト3が同じチャンネルで埋まらないようにする（2026-08-26 追加）。

    「ニュース」で1〜3位すべてが同じ局の同じシリーズになった。再生数順としては正しいが、
    大きく出るカードは3枚だけなので、そこが同じ配信者3連続だと「まとめ」に見えない。
    4位以下の並びは動かさず、**先頭3枠だけ**違うチャンネルになるよう繰り上げる。
    （チャンネルが3つ未満しか無いジャンルでは、できる範囲でだけ効く）
    """
    top, rest, used = [], [], set()
    for v in vids:
        c = v.get('channelTitle', '')
        if len(top) < 3 and c not in used:
            used.add(c)
            top.append(v)
        else:
            rest.append(v)
    return top + rest


def cap_channel(vids, cap=3):
    """1つのタブが同じチャンネルで埋め尽くされるのを防ぐ（同チャンネルは cap 本まで）。

    2026-08-26 実測: 「怖い」20本中18本(90%)、「おもしろ」20本中17本(85%)が
    Fischer's 1チャンネルだった。再生数順としては正しいが、
    「ジャンルの棚」としては機能しないので上限を設ける。

    ⚠️ theme_videos() の中でだけ使う。
       うっちーPの歌タブ(own_songs)は100%自チャンネルで正しいので、絶対に通さないこと。
    """
    out, cnt = [], {}
    for v in vids:
        c = v.get('channelTitle', '')
        if cnt.get(c, 0) >= cap:
            continue
        cnt[c] = cnt.get(c, 0) + 1
        out.append(v)
    return out


def search_ids(q, dur, days=None):
    """1クエリ分の動画IDを返す。days を指定するとその日数以内に公開された動画に限定する。

    maxResults=50 は search.list の上限。**search.list は1回100ユニット固定で
    maxResults を増やしても消費は変わらない**ので、候補は取れるだけ取る。
    """
    p = {'part': 'id', 'type': 'video', 'order': 'viewCount', 'q': q,
         'regionCode': REGION, 'relevanceLanguage': LANG,
         'videoDuration': dur, 'safeSearch': 'moderate', 'maxResults': 50}
    if days:
        after = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
        p['publishedAfter'] = after.strftime('%Y-%m-%dT%H:%M:%SZ')
    global _search_calls
    _search_calls += 1                             # 殿堂入りを回すかの判断に使う実消費カウンタ
    s = api('search', p)
    return [i['id']['videoId'] for i in s.get('items', [])
            if i.get('id', {}).get('videoId')]


def read_json(path, default):
    """壊れた/空のキャッシュで毎日の更新を止めない。読めなければ既定値を返す。

    🚨 2026-08-27: history.json が0バイトになっていて、その json.load でビルドが
       いきなり例外死した。**過去の記録が壊れているだけで今日の更新を落とすのは間違い**。
       読めなかったことはログに必ず出す（黙って握り潰さない）。
    """
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print('WARN %s を読めない（%s）。空として続行する'
              % (os.path.basename(path), str(e)[:60]))
        return default


def write_json(path, obj):
    """JSONを安全に書く。一時ファイルへ書き切ってから置き換える。

    🚨 2026-08-27 事故対応: 以前は `json.dump(obj, open(path,'w'))` と書いていた。
       open('w') はその場で中身を消すので、書き終える前に落ちると **空ファイル**が残る。
       実際に data.json と history.json が0バイトになった。
       一時ファイルに書き切って os.replace で差し替えれば、途中で落ちても元が残る。
    """
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


_pool = None            # pool.json の中身（起動時に1回だけ読む）
_pool_dirty = False


def _now_jst():
    """GitHub Actions は UTC で動くので、記録・表示はすべて日本時間に揃える。"""
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)


def pool_key(key, days, queries):
    """キャッシュの鍵は「棚・窓・検索語」の組。検索語を差し替えた日に古い語の結果を再利用しないため。"""
    return '%s:%d:%s' % (key, days, '|'.join(queries or []))


def pool_get(key, days, queries=None):
    """直近 POOL_TTL_H 時間以内に同じ条件で取った検索結果(動画IDの一覧)があれば返す。無ければ None。"""
    global _pool
    if _pool is None:
        _pool = read_json(POOL, {})
    e = _pool.get(pool_key(key, days, queries))
    if not e or not e.get('ids'):
        return None
    try:
        t = datetime.datetime.strptime(e.get('fetched', ''), '%Y-%m-%d %H:%M')
        age_h = (_now_jst().replace(tzinfo=None) - t).total_seconds() / 3600.0
    except Exception:
        return None
    if age_h < 0 or age_h > POOL_TTL_H:
        return None
    print('   └ 検索プール再利用（%.1fh前に取得・検索0回）' % age_h)
    return list(e['ids'])


def pool_put(key, days, ids, queries=None):
    global _pool, _pool_dirty
    if _pool is None:
        _pool = read_json(POOL, {})
    # 同じ棚の古い鍵（前の検索語・前の窓）は消す＝ファイルが際限なく育たない
    for k in [k for k in _pool if k.split(':')[0] == key]:
        del _pool[k]
    _pool[pool_key(key, days, queries)] = {'fetched': _now_jst().strftime('%Y-%m-%d %H:%M'),
                                           'ids': list(ids)}
    _pool_dirty = True


def pool_save():
    """変更があった時だけ書く（差分の無い日に commit を汚さない）。"""
    if _pool is not None and _pool_dirty:
        write_json(POOL, _pool)


def older_than_a_day(asof, now):
    """引き継いだデータが本当に古いかを、日付ではなく**経過時間**で判定する。

    同じ日に2回走ったときや、日付をまたいで数時間しか経っていないときに
    「本日の取得に失敗しました」と全タブへ出すのは事実に反する。
    毎日更新のサイトなので、24時間を超えて初めて「古い」と呼ぶ。
    形式が読めないときは安全側（古い＝注意書きを出す）に倒す。
    """
    try:
        a = datetime.datetime.strptime(asof[:16], '%Y-%m-%d %H:%M')
        b = datetime.datetime.strptime(now[:16], '%Y-%m-%d %H:%M')
        return (b - a).total_seconds() > 24 * 3600
    except Exception:
        return True


def filter_lang(vids, key=None):
    """検索候補から「そのエディションの対象言語に合わないタイトル」を落とす。

    🇯🇵 JP版（既定）: タイトルにかなが1文字も無い動画を外国語として除外（2026-09-02）。
       relevanceLanguage=ja でも英語のK-POP解説・韓国語の大食い・中国語の動画が混ざる。
       カテゴリ急上昇(総合・音楽・ゲーム等)には掛けない（Stray Kids 等の英語MVは正しく載せたいため。
       category_videos() はこの関数を呼ばない＝影響なし）。
    🇺🇸 EN版: 逆に、タイトルにCJK文字（かな・漢字・ハングル）を含む動画を除外する
       （2026-09-03 内田さん決裁「Trending in Japan」枠以外の英語タブに日本語/韓国語タイトルを出さない）。
       「Trending in Japan」枠は trending() を直接使い、この関数を通らないので対象外。
       key が EN_CJK_TITLE_OK の棚（Cute）だけは題名の日本語を外さない（2026-10-09・理由は同定数の注記）。
       key を見るのは英語版だけ。日本語版は key を渡されても何も変わらない。
    """
    if EDITION == 'en':
        cjk_ids = set() if key in EN_CJK_TITLE_OK else set(
            v['videoId'] for v in vids
            if re.search(r'[぀-ヿ㐀-鿿가-힣]', v.get('title', '')))
        if cjk_ids:
            print('   └ drop %d CJK-titled videos (off-brand for an English tab)' % len(cjk_ids))
        vids = [v for v in vids if v['videoId'] not in cjk_ids]

        # 🆕 2026-10-09: 他の言語と申告されている動画を外す（理由と実測は EN_LANG_OK の注記）。申告が無ければ残す。
        def _other(code):
            return bool(code) and code.split('-')[0].lower() not in EN_LANG_OK

        def _why(v):
            for code in (v.get('alang'), v.get('tlang')):
                if _other(code):
                    return code.split('-')[0].lower()
            return 'named in title' if EN_LANG_WORDS.search(v.get('title', '')) else None

        far = [v for v in vids if _why(v)]
        if far:
            _codes = sorted(set(_why(v) for v in far))
            print('   └ drop %d videos in another language (%s)' % (len(far), ', '.join(_codes)))
            _far = set(v['videoId'] for v in far)
            vids = [v for v in vids if v['videoId'] not in _far]
        return vids
    _jp = [v for v in vids if re.search(r'[ぁ-んァ-ヶー]', v.get('title', ''))]
    if len(vids) - len(_jp):
        print('   └ かなの無いタイトル%d本を外す（外国語の動画）' % (len(vids) - len(_jp)))
    return _jp


def fresh_ids(key):
    """FRESH に載っている棚の「新着だけの候補」の動画IDを返す。載っていない棚は空。

    ここでは例外を上げない。新着が1日取れなくても元の候補で棚は作れるので、ここで落として
    棚ごと前日分の引き継ぎにするほうが損が大きい。取れなかったことは必ずログに出す。
    検索プールの鍵は「棚+new」。pool_put() は同じ棚名の古い鍵を消すので、元の検索の鍵と
    棚名を分けておかないと互いに消し合う。
    """
    specs = FRESH.get(key) if key else None
    if not specs:
        return []
    sig = ['%s/%s/%d' % s for s in specs]          # 語・長さ・窓のどれかを変えた日は取り直す
    ids = pool_get(key + '+new', 0, sig)
    if ids is not None:
        return ids
    ids, ok = [], True
    for q, dur, days in specs:
        try:
            got = search_ids(q, dur, days)
        except Exception as e:
            print('   └ 新着の検索「%s」(直近%d日)は取れず: %s' % (q, days, str(e)[:80]))
            ok = False
            continue
        print('   └ 新着の検索「%s」(直近%d日) %d本' % (q, days, len(got)))
        ids += [i for i in got if i not in ids]
    if ok and ids:                                 # 一部でも落ちた日は残さない＝次の実行で取り直す
        pool_put(key + '+new', 0, ids, sig)
    return ids


def theme_videos(queries, dur, window=None, key=None):
    """検索でそのジャンルの候補を集める。**窓は1つ、検索は1クエリ1回だけ**。

    🚨 期間を絞る理由（2026-08-26 実測で判明した最大の欠陥）:
      期間指定なしで order=viewCount を投げると、返るのは「歴代いちばん再生された動画」。
      実測では13タブ中9タブの公開日中央値が3年以上前（おもしろ・怖いは7.8年前）で、
      直近1年の動画はサイト全体の15%しかなかった。
      歴代ランキングは明日も同じ顔ぶれなので、**「毎日更新」が事実上ウソになる**。

    🚨 階段（7→14→30と何度も投げ直す方式）を 2026-08-27 に廃止した理由:
      search.list には総合10,000ユニットとは別枠の**日次上限**があり、
      投げ直すたびにそこが減る。実際その日のうちに枯れてビルドが carry-over に落ちた。
      広い窓(FILL_DAYS=31日)で**1回だけ**取れば、狭い窓の結果はその部分集合なので、
      あとは公開日で振り分けるだけで済む＝**同じ情報が3分の1の検索回数で手に入る**。
      ベスト3の鮮度は rank_today(max_age=...) が、4位以下は topup() が受け持つ。
    """
    global _last_window
    days = window or FILL_DAYS
    _last_window = '直近%d日' % days
    ids = pool_get(key, days, queries) if key else None  # 同じ日の再実行なら検索せずIDを再利用
    if ids is None:
        ids = []
        for q in queries:
            for vid in search_ids(q, dur, days):
                if vid not in ids:             # 同じ動画が2クエリに出るので重複除去
                    ids.append(vid)
        if key:
            pool_put(key, days, ids, queries)
    # 🆕 2026-10-09: 新着だけの候補を足す（理由と実測は FRESH の注記）。プールへ残した後で混ぜるので、
    #    元の検索の再利用分と新着の再利用分は別々に管理される。
    newer = fresh_ids(key)
    if newer:
        _fresh_only[key] = set(i for i in newer if i not in ids)   # FRESH_MAX の数え方に使う
        ids = list(ids) + [i for i in newer if i not in ids]
        _last_window = '直近%d日＋新着%d日' % (days, min(s[2] for s in FRESH[key]))
    # ここでは cap_channel を掛けない。プールを先に3本/chへ絞ると、
    # rank_today() が「その日の伸び」で選ぶ前に再生数順で切られてしまうため。
    vids = dedupe_titles(sorted(hydrate(ids), key=lambda x: -x['views']))
    vids = filter_lang(vids, key)
    # 🆕 2026-11-28 棚に合わない型の動画を題名で外す（THEME_TITLE_NG）。候補が痩せる日は外さない（棚を空にしない）。
    _ng = THEME_TITLE_NG.get(key) if EDITION == 'jp' else None
    if _ng:
        _kept = [v for v in vids if not any(w in v.get('title', '') for w in _ng)]
        if len(_kept) >= 30:
            print('   └ 棚に合わない型の%d本を外す（%d→%d本）' % (len(vids) - len(_kept), len(vids), len(_kept)))
            vids = _kept
        else:
            print('   └ ⚠️ 棚に合わない型を外すと%d本しか残らないので、今日は外さない' % len(_kept))
    fresh = len([v for v in vids if age_days(v) <= TODAY_MAX_AGE])
    print('   └ 直近%d日で%d本（うち%d日以内=%d本）' % (days, len(vids), TODAY_MAX_AGE, fresh))
    return vids                                # 振り分けは rank_today() と topup() が行う


_cat_key = ''           # いま処理中の棚のキー（CATEGORY_EXCLUDE の引き当てに使う）


def category_videos(cats, dur, region=None):
    """カテゴリ別の「今日の急上昇」。**検索枠を一切使わず1ユニット**で、
    YouTube 自身が今日いちばん伸びていると判定した並びがそのまま返る。

    search.list(order=viewCount) との決定的な違いは、あちらが「期間内の再生数合計」で
    並ぶため古い動画ほど有利なのに対し、こちらは最初から「今日の勢い」で並んでいること。
    上の段が「今日の棚」である以上、取れるならこちらが常に正しい（2026-08-27 内田さん指摘）。
    region を渡すとその地域の急上昇を取る（2026-11-29 追加。英語版 J-Music が US のビルド中に
    日本の音楽の急上昇を取るため。渡さなければ今までどおりエディションの REGION）。
    """
    global _last_window
    _last_window = '今日の急上昇（カテゴリ別）'
    if isinstance(cats, str):
        cats = [cats]
    ids = []
    for c in cats:
        try:
            v = api('videos', {'part': 'id', 'chart': 'mostPopular', 'videoCategoryId': c,
                               'regionCode': region or REGION, 'maxResults': 50})
        except Exception as e:
            # 1カテゴリが落ちても他で続ける（旅行19のようにJPで404になるものがある）
            print('   └ カテゴリ%s は取得できず: %s' % (c, str(e)[:60]))
            continue
        for i in v.get('items', []):
            if i['id'] not in ids:
                ids.append(i['id'])
    vids = hydrate(ids)
    if dur == 'long':
        vids = [x for x in vids if x.get('_secs', 0) >= LONG_MIN_SEC]
    else:
        vids = [x for x in vids if x.get('_secs', 0) > SHORTS_MAX_SEC]
    # 縦横比は hydrate() が弾く。ここは名乗りだけの保険（#short / #shorts / #shortvideo）
    vids = [x for x in vids if '#short' not in x['title'].lower()]
    vids = dedupe_titles(vids)
    ng = CATEGORY_EXCLUDE.get(_cat_key or '')
    if ng:
        kept = [v for v in vids if not any(w.lower() in v['title'].lower() for w in ng)]
        if len(kept) >= 5:
            print('   └ 他タブ担当の%d本を除外（%d→%d本）' % (len(vids) - len(kept), len(vids), len(kept)))
            vids = kept
    return vids


_last_top_age = 0       # 直近の rank_today でベスト3に使った最古の公開日数（タブの説明に出す）


def _pace(v):
    """伸び順に並べる時の「1日の伸び」。前日比があればそれ、無ければ1日あたりの再生数。"""
    d = v.get('delta')
    if isinstance(d, int) and d > 0:
        return d
    days = max(1, age_days(v))
    return v.get('views', 0) / float(days) * (1.0 if days <= 3 else PACE_LATE)


def rank_today(pool, hist, hof_ids, keep_order=False, tiers=NORMAL_TIERS, block=frozenset(),
               tired=frozenset(), limit=None):
    """上の段（今日の1・2・3）の並び順を決める。

    🚨 ここが「上の段と下の段で同じ画面が出ないようにする」中核（内田さん指定 2026-08-26）。
      1. **前日からの伸び(delta)の大きい順**に並べる。総再生数順だと「昔から強い動画」が
         何日も居座って日替わりにならず、下の段(殿堂入り)と同じ顔ぶれになってしまう。
         毎日すべての候補の再生数を history.json に残しているので、その差＝1日の伸び。
         **APIの追加消費はゼロ**（すでに取得済みの数値の引き算だけ）。
      2. 殿堂入りに入っている動画は**明示的に外す**。下の段は「直近90日より前」が大半なので
         普通は被らないが、90日以内に出た歴代級の特大ヒットだけは両方に載りうるため。
      3. 伸びのデータが足りない日（初回ビルド等）は総再生数順にフォールバックする。
         並びが多少弱くなっても、空にするよりはるかにマシ。

    🚨 2026-09-02 ベスト3の選び方を「新しい層から順に」へ変更（内田さん指摘）:
      tiers=(3,7,14) なら、まず公開3日以内の候補から別チャンネルで3本埋める。足りない分だけ
      7日以内→14日以内へ広げる。上限の内側なら何日前でも同列、だった以前の方式では
      伸びの絶対量が大きい古い動画が何日も居座り、通常タブのベスト3は公開16〜26日前が普通だった。
      block には「連日居座り(streak上限)」「先に他タブへ出した動画」を渡す。ベスト3からは外すが
      4位以下には残す（消さない）。block を除くと3本に満たない時だけ block も許す＝棚を空にしない。
    """
    global _last_mode, _last_top_age
    live = [v for v in pool if v['videoId'] not in hof_ids]
    if not live:
        live = list(pool)                          # 全部が殿堂入りなら除外は諦める（空にしない）
    n_hof = len(pool) - len(live)

    max_age = tiers[-1]
    # 🚨 最終防波堤（2026-08-27）。ここまでのどの経路を通っても、
    #    上の段には max_age より古い動画を出さない。前日引き継ぎで歳を取った分もここで落ちる。
    #    ただし全部落ちて空になるくらいなら、新しい順に3本だけ残す（空はタブを殺すため）。
    fresh = [v for v in live if age_days(v) <= max_age]
    if len(fresh) < 3:
        rescued = sorted(live, key=age_days)[:3]
        if rescued:
            print('   └ %d日以内が%d本しか無いため、新しい順に%d本だけ残す（最古%d日）'
                  % (max_age, len(fresh), len(rescued), age_days(rescued[-1])))
        live = rescued
    else:
        if len(fresh) < len(live):
            print('   └ 古すぎる%d本を上の段から除外（%d日超）' % (len(live) - len(fresh), max_age))
        live = fresh

    if keep_order:
        # カテゴリ別急上昇は YouTube 側の並びがそのまま「今日の勢い」。自前で並べ替えない。
        mode = '急上昇順（YouTube判定）'
        ordered = list(live)
    else:
        for v in live:
            prev = hist.get(v['videoId'])
            v['delta'] = (v['views'] - prev) if isinstance(prev, int) else None
        buzz = [v for v in live if isinstance(v.get('delta'), int) and v['delta'] > 0]
        # 閾値を20本固定にすると、候補プールの小さいジャンルが永久に伸び順にならない。
        # 「上位3枚を伸び順で埋められるだけの本数」があれば伸び順を採用する。
        need = max(3, min(LIST_N, len(live) // 2))
        if len(buzz) >= need:
            # 🚨 前日比が無い動画（＝今日初めて候補に入った新しい動画）を落とさない（2026-09-02）。
            #    以前は伸び順の日は buzz だけを並べていたので、いちばん新しい動画が
            #    「履歴が無い」という理由で初日は必ずベスト3から漏れていた（旬タブで致命的）。
            #    伸び順の後ろに、履歴の無い動画を勢い(1日あたり再生数)順で繋ぐ。
            # 🚨 2026-10-09: ただし公開 PACE_MAX_AGE 日以内の新着は後ろへ繋がず、1日あたりの再生数を
            #    伸びの見立てにして伸び順の列へ混ぜる。後ろへ繋ぐだけだと、伸び順の動画が17本以上ある
            #    棚では新着が20位の外に落ち、ベスト3に選ばれない限り初日は出なかった。
            young = [v for v in live if v.get('delta') is None and age_days(v) <= PACE_MAX_AGE]
            newcomers = sorted([v for v in live if v.get('delta') is None and age_days(v) > PACE_MAX_AGE],
                               key=lambda x: -osusume_score(x))
            ordered = sorted(buzz + young, key=lambda x: -_pace(x)) + newcomers
            mode = '前日からの伸び順'
        else:
            ordered = sorted(live, key=lambda x: -x['views'])
            mode = '再生回数順（前日比のデータが%d本しか無いため）' % len(buzz)
    _last_mode = mode
    ordered = cap_channel(ordered)

    # ── ベスト3: 新しい層から、別チャンネルで、居座り・他タブ既出を避けて埋める ──
    top, used_ch, picked = [], set(), set()

    def take(cands):
        for v in cands:
            if len(top) >= 3:
                return
            if v['videoId'] in picked or v['channelTitle'] in used_ch:
                continue
            top.append(v)
            picked.add(v['videoId'])
            used_ch.add(v['channelTitle'])

    for t in tiers:
        # 大きく出るカードには再生数の下限を置く。新しいだけで誰も観ていない動画を
        # 1位にしない（実測: アイドルの3日以内は24回・85回・498回だった）。
        take([v for v in ordered if age_days(v) <= t and v['videoId'] not in block
              and v.get('views', 0) >= FILL_MIN_VIEWS])
        if len(top) >= 3:
            break
    if len(top) < 3:                               # 居座り・既出・下限を除くと埋まらない → 許す
        take([v for v in ordered if v['videoId'] not in picked])
    if len(top) < 3:                               # それでも足りなければチャンネル重複も許す
        used_ch.clear()
        take([v for v in ordered if v['videoId'] not in picked])
    rest = [v for v in ordered if v['videoId'] not in picked]
    # 4位以下でも再生数が極端に少ないものは末尾へ（枠が余った時だけ出る）。
    # 🆕 2026-10-09: 棚に出ずっぱりの動画(tired)もその手前へ回す（消さない。理由は SHELF_MAX_DAYS の注記）。
    #    急上昇の棚(keep_order)は YouTube の並びが主役なので触らない。
    _tired = frozenset() if keep_order else tired
    _sunk = len([v for v in rest[:max(0, LIST_N - len(top))] if v['videoId'] in _tired])
    rest.sort(key=lambda v: (v.get('views', 0) < FILL_MIN_VIEWS) * 2 + (v['videoId'] in _tired))
    if _sunk:
        print('   └ 出ずっぱりの%d本を後ろへ回す（代わりが足りなければ残る）' % _sunk)
    if limit and not keep_order:
        # limit=(動画IDの集合, 上限本数)。集合に入る動画は上限まで並べ、超えた分は列の最後へ回す
        # （消さない。他の候補が足りなければ出る）。使いどころは FRESH_MAX の注記を参照。
        _ids, _max = limit
        _n = len([v for v in top if v['videoId'] in _ids])
        _head, _over = [], []
        for v in rest:
            if v['videoId'] in _ids:
                if _n >= _max:
                    _over.append(v)
                    continue
                _n += 1
            _head.append(v)
        rest = _head + _over
    out = (top + rest)[:LIST_N]
    _last_top_age = max([age_days(v) for v in top] or [0])
    print('   └ 上の段: %s / 候補%d本→%d本（殿堂入り除外%d本）／ベスト3は公開%d日以内'
          % (mode, len(pool), len(out), n_hof, _last_top_age))
    return out


def osusume_score(v):
    """4位以下に並べる順番＝「人が見たいと思うか」をPMの基準で数値にしたもの。

    1) 主軸は **勢い（1日あたりの再生数）**。総再生数で並べると古い動画ほど有利になり、
       それが今回の「5年前の動画が1位」の直接の原因だった。1日あたりに直せば、
       3日で10万回の動画が、300年かけて50万回の動画に正しく勝つ。
    2) **コメント率**を軽く加点する。再生されただけでなく人が反応した＝話題になっている証拠。
       ただし主役はあくまで勢いなので、効き目は最大1.3倍までに抑える
       （コメント欄が荒れているだけの動画を上げないため）。
    3) 同じ勢いなら**新しいほう**をわずかに上にする。毎日見にくる人にとっては、
       昨日と同じ顔ぶれが並ぶことがいちばんの離脱理由になる。
    """
    days = max(1, age_days(v))
    if days >= 10 ** 5:                       # 公開日が読めない動画は最下位へ
        return 0.0
    per_day = v['views'] / float(days)
    rate = (v.get('comments', 0) / float(v['views'])) if v.get('views') else 0.0
    engage = 1.0 + min(0.3, rate * 100)       # コメント率1%で頭打ちの+30%
    recency = 1.0 if days <= 7 else max(0.85, 1.0 - (days - 7) * 0.006)
    return per_day * engage * recency


_used_ids = set()       # このビルドで既にどこかのタブに出した動画（並びの重複を減らす用）


def demote_used(vids, keep_head=0):
    """既に他のタブへ出した動画を後ろへ回す。**消さずに順番を下げるだけ**。
    カテゴリを束ねるとエンタメとおもしろのように候補が重なる棚が出るので、
    せめて並び順が同じにならないようにする（消すと棚が痩せるので消さない）。"""
    head, tail = vids[:keep_head], vids[keep_head:]
    unused = [v for v in tail if v['videoId'] not in _used_ids]
    used = [v for v in tail if v['videoId'] in _used_ids]
    return head + unused + used


def topup(vids, pool, hof, want=LIST_N, max_age=FILL_DAYS, tired=frozenset()):
    """ベスト3の鮮度はそのままに、4位以下を「おすすめ順」で20位まで埋める。

    pool は検索の窓で取った候補一式。すでに載っているものと殿堂入りを除き、
    再生数が極端に少ないものも外したうえで osusume_score の高い順に足す。
    max_age より古いものは足さない（旬タブは14日・通常タブは31日。2026-09-02:
    エンタメの末尾に31日前の訃報が毎日残っていた対策）。
    cap_channel は **足したあとの全体**に掛ける。ベスト3が先頭にあるので、
    先に確定した上位は必ず残り、同じチャンネルばかりが下に並ぶことだけを防げる。"""
    if len(vids) >= want:
        return vids
    have = set(v['videoId'] for v in vids)
    cand = [v for v in pool
            if v['videoId'] not in have and v['videoId'] not in hof
            and v.get('views', 0) >= FILL_MIN_VIEWS and age_days(v) <= max_age]
    if not cand:
        return vids
    # 出ずっぱりの動画(tired)は、おすすめ順の後ろへ回す（2026-10-09・消さない）
    cand.sort(key=lambda x: (x['videoId'] in tired, -osusume_score(x)))
    merged = cap_channel(vids + cand)[:want]
    print('   └ 4位以下を直近%d日のおすすめで補完: %d本 → %d本'
          % (max_age, len(vids), len(merged)))
    return merged


def norm_title(t):
    """比較用にタイトルを正規化する。記号・空白・大小文字の違いを潰す。"""
    return ''.join(ch for ch in t.lower() if ch.isalnum())[:24]


def dedupe_titles(vids):
    """ほぼ同じタイトルの動画を除く。
    同じ内容が連番・再アップ・自動生成で複数出るチャンネルがあり、
    そのままだとベスト3が同じ動画で埋まる（2026-08-26「びっくり」で実際に発生）。"""
    out, seen = [], set()
    for v in vids:
        k = norm_title(v['title'])
        if k and k in seen:
            continue
        seen.add(k)
        out.append(v)
    return out


def trending(region=None):
    """総合タブ=今日の急上昇。mostPopular は1ユニットで済む公式エンドポイント。

    maxResults を 50（APIの上限）にしているのは、unplayable() の除外が効いたときに
    20位まで埋まらなくなるのを防ぐため。取得件数を増やしてもクォータは1ユニットのまま。

    region を渡すと、そのエディションの既定REGIONとは別の地域を1回だけ取れる。
    英語版の「Trending in Japan」タブが REGION=US のビルド中に REGION=JP を取るのに使う
    （2026-09-03 追加。global REGION を書き換えないので副作用が無い）。
    """
    v = api('videos', {'part': 'id', 'chart': 'mostPopular',
                       'regionCode': region or REGION, 'maxResults': 50})
    return hydrate([i['id'] for i in v.get('items', [])])   # 20本への絞り込みは main() 側


def scan_own_channel():
    """チャンネル全動画を走査して歌の上位をキャッシュに書く（約250ユニット）。
    search.list に channelId+order=viewCount を渡すと直近分しか索引されず誤った結果になるため、
    uploads プレイリストを全ページ辿るのが唯一の正解ルート（2026-08-26 実測）。"""
    ch = api('channels', {'part': 'contentDetails', 'id': CHANNEL_ID})
    uploads = ch['items'][0]['contentDetails']['relatedPlaylists']['uploads']
    ids, seen, token, pages = [], set(), None, 0
    while True:
        p = {'part': 'contentDetails', 'playlistId': uploads, 'maxResults': 50}
        if token:
            p['pageToken'] = token
        r = api('playlistItems', p)
        for i in r.get('items', []):
            vid = i['contentDetails']['videoId']
            if vid not in seen:                # ページ跨ぎで同じIDが返ることがある
                seen.add(vid)
                ids.append(vid)
        token = r.get('nextPageToken')
        pages += 1
        if not token or pages > 200:           # 暴走ガード
            break
    vids = hydrate(ids, drop_vertical=False)   # 自分の動画は縦でも載せる
    vids.sort(key=lambda x: -x['views'])
    songs = [v for v in vids if any(h in v['title'] for h in SONG_HINT)][:60]
    write_json(OWNCH, {'channelId': CHANNEL_ID, 'scanned': len(vids),
                       'updated': datetime.date.today().isoformat(), 'songs': songs})
    print('own channel rescan: %d本 -> 歌%d本' % (len(vids), len(songs)))
    return songs


def own_songs():
    """うっちーPの歌トップ。曲の顔ぶれは滅多に変わらないのでキャッシュを使い、
    再生数だけ取り直す（2ユニット）。30日を超えたらフル再走査＝APIデータ30日ルールも満たす。"""
    songs, stale = [], True
    c = read_json(OWNCH, None)
    if c:
        songs = c.get('songs', [])
        try:
            age = (datetime.date.today() -
                   datetime.date(*[int(x) for x in c.get('updated', '2000-01-01').split('-')])).days
            stale = age > 25                   # 30日ルールに余裕を持たせて25日で再走査
        except Exception:
            stale = True
    if stale or not songs:
        songs = scan_own_channel()
    fresh = hydrate([v['videoId'] for v in songs[:LIST_N]], drop_vertical=False)
    fresh.sort(key=lambda x: -x['views'])
    return fresh[:LIST_N]


# ---------------------------------------------------------------- チャンネルの新着から作る棚
# 🆕 2026-11-28 新設。内田さん「自分で毎日開きたくなる」ための作り直し（PM設計）。
# 🚨 なぜ検索・急上昇でなくチャンネルの新着か（2026-11-28 実測）:
#    ニュース棚はYouTubeのニュース急上昇(カテゴリ25)をそのまま並べていて、20本中17本が公開3〜9日前・
#    ベスト3が「公開から3日」だった（急上昇は「数日の勢い」で並ぶので、朝に開く人には昨日の話になる）。
#    エンタメ棚は検索語「芸能界」の上位が「緊急搬送か!?」型の作り話動画で埋まり、15日前の動画も混ざっていた。
#    → 信頼できる発信元（テレビ局・新聞社・通信社・芸能ニュース局）の uploads プレイリストを直接読み、
#      「公開からの時間あたりの再生数」で並べる。search.list は1回も使わない（playlistItems=1u / videos.list=1u）。
# 発信元は sources.json（日本版）/ en/sources.json（英語版）に置く＝コードを触らずにチャンネルを足せる。
SOURCES = os.path.join(HERE, 'sources.json')
_sources = None
# ニュースだけの更新で取り直す棚（日本版 / 英語版）。configure_edition('en') で差し替える。
NEWS_KEYS = ('news',)
# 釣り題名の語。ニュース棚の末尾に足す急上昇(カテゴリ25)にだけ使う（局の動画には掛けない）。
BAIT_WORDS = ('ざまぁ', 'ざまあ', 'ｗｗｗ', 'wwww', '号泣', '末路', '大誤算', '暴露', 'ブチギレ', '崩壊', '終了',
              '朗報', '悲報', '閲覧注意', '激震', '衝撃の')
NEWS_TIME_BASE_H = 6    # 並びの式 views/(経過時間h+6) の +6。公開直後の数十回の動画が1位にならないようにする


def load_sources():
    """sources.json を読む。壊れていても落とさず空で返す（その棚は従来の取得経路へ戻る）。"""
    global _sources
    if _sources is None:
        _sources = read_json(SOURCES, {})
    return _sources


def source_cfg(key):
    """その棚が「チャンネルの新着」で作れるなら設定を返す。channels が空・未定義の棚は None。"""
    c = load_sources().get(key)
    return c if isinstance(c, dict) and c.get('channels') else None


def _utc(ts):
    """'2026-11-28T01:23:45Z' -> UTC の aware datetime。読めなければ None。"""
    try:
        return datetime.datetime.strptime((ts or '')[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def hours_since(v, now=None):
    """公開からの経過時間(h)。pubTs が無い動画（古い台帳）は None＝日数のほうへ戻る。"""
    t = _utc(v.get('pubTs'))
    if t is None:
        return None
    return max(0.0, ((now or _utcnow()) - t).total_seconds() / 3600.0)


def uploads_of(channel_id, since_hours, now, max_pages=2):
    """チャンネルの uploads（ID の UC を UU に替えたプレイリスト）から、since_hours 以内の動画IDを返す。
    1ページ50本で1ユニット。新しい順に並んでいるので、窓より古い動画が出たらそこで打ち切る
    （playlistItems の contentDetails.videoPublishedAt は公開時刻＝videos.list を待たずに窓で切れる）。"""
    if not (channel_id or '').startswith('UC'):
        return []
    pl = 'UU' + channel_id[2:]
    ids, token = [], None
    for _ in range(max_pages):
        p = {'part': 'contentDetails', 'playlistId': pl, 'maxResults': 50}
        if token:
            p['pageToken'] = token
        r = api('playlistItems', p)
        old = False
        for i in r.get('items', []):
            cd = i.get('contentDetails', {})
            t = _utc(cd.get('videoPublishedAt'))
            if t is not None and (now - t).total_seconds() / 3600.0 > since_hours:
                old = True
                continue
            if cd.get('videoId'):
                ids.append(cd['videoId'])
        token = r.get('nextPageToken')
        if old or not token:
            break
    return ids


def channel_pool(cfg, since_hours, now):
    """設定の全チャンネルの新着を集めて hydrate する。1チャンネルが落ちても他で続ける
    （全部落ちた時だけ例外＝棚ごと前日分の引き継ぎになる）。縦動画・70秒以下・配信中/予定のライブは載せない。"""
    ids, seen, failed, per = [], set(), [], []
    # 🆕 2026-11-28 チャンネルごとの条件（sources.json の各チャンネルに書ける・無ければ棚全体の設定のまま）:
    #   require_title … そのチャンネルだけ、題名にこの語がある動画に絞る
    #                   （例: 世界のニュースを出す通信社から日本の話題だけ／総合チャンネルからニュース枠だけ）
    #   pages         … そのチャンネルだけ新着を何ページ読むか（1日に何十本も上げる通信社は多めに読まないと半日ぶんしか見えない）
    need = {}                                       # 動画ID -> そのチャンネルの require_title（正規表現）
    for ch in cfg['channels']:
        try:
            got = uploads_of(ch['id'], since_hours, now, int(ch.get('pages', cfg.get('pages', 2))))
        except Exception as e:
            failed.append(ch.get('name', ch['id']))
            print('   └ チャンネル取得失敗 %s: %s' % (ch.get('name', ch['id']), str(e)[:80]))
            continue
        per.append('%s=%d' % (ch.get('name', ch['id'])[:10], len(got)))
        try:
            rq = re.compile(ch['require_title'], re.I) if ch.get('require_title') else None
        except re.error as e:
            # 設定の書き間違いで棚ごと落とさない（条件なしで通すと関係ない動画が並ぶので、そのチャンネルは今回載せない）
            print('   └ require_title の書式エラー %s: %s → このチャンネルは今回載せない' % (ch.get('name', ch['id']), e))
            continue
        for i in got:
            if i not in seen:
                seen.add(i)
                ids.append(i)
                if rq:
                    need[i] = rq
    if not ids and failed:
        raise RuntimeError('全チャンネルの取得に失敗（%d件）' % len(failed))
    vids = hydrate(ids) if ids else []
    if need:
        n_before = len(vids)
        vids = [v for v in vids if v['videoId'] not in need or need[v['videoId']].search(v.get('title', ''))]
        print('   └ チャンネルごとの題名条件で %d本 → %d本' % (n_before, len(vids)))
    n0 = len(vids)
    vids = [v for v in vids if v.get('_secs', 0) > SHORTS_MAX_SEC and not v.get('live')]
    print('   └ チャンネル%d本（失敗%d）から新着%d本 → 70秒超・ライブ除外後%d本 [%s]'
          % (len(cfg['channels']), len(failed), n0, len(vids), ' '.join(per)))
    return vids


def _ng_re(words):
    """ng_title（正規表現の断片のリスト）を1本の正規表現にする。空なら None。"""
    words = [w for w in (words or []) if w]
    return re.compile('|'.join(words), re.I) if words else None


# ── 同じ話題の動画を数える（2026-11-28 PM検証で追加） ─────────────────────────────
# 局の新着を伸び順に並べただけだと、大きな出来事があった日は棚がその1件で埋まる
# （実測 11/28 朝: ニュース20本中16本が同じ「問責決議案」）。毎日開く人が見たいのは「今日の主な話題が一通り」。
# → 題名の漢字2文字の並び（＋3文字以上のカタカナ語）が TOPIC_SHARE 個以上重なる動画を同じ話題とみなし、
#   同じ話題は sources.json の per_topic 本まで・ベスト3は別の話題から選ぶ。あふれた分は消さず、
#   棚が埋まらない時だけ末尾に戻す。どの記事にも出る語（総理・逮捕・番組名など）は数えない。
TOPIC_SHARE = 3
_TOPIC_STOP = set('高市 市総 総理 首相 大臣 政府 日本 速報 解説 記者 会見 報道 東京 大阪 中継 逮捕 容疑 疑者 警察 事件 事故 '
                  '死亡 男性 女性 現場 映像 発表 午前 午後 今日 明日 最新 独自 緊急 特集 密着 全国 公開 登壇 出演 披露 '
                  '主演 映画 舞台 挨拶 台挨 新曲 発売 決定 開催 イベ 登場 祝福 初日 完成 試写 写会 生放 放送 '
                  'ニュース ノーカット コメント ステーション チャンネル スーパー インタビュー イベント トーク メッセージ '
                  'ライブ ドラマ アニメ テレビ'.split())


def topic_grams(title):
    """題名から「話題の手がかり」を取り出す。漢字の並びは2文字ずつ、カタカナ語は語ごと。"""
    g = set()
    for run in re.findall(u'[一-鿿々]{2,}', title or ''):
        for i in range(len(run) - 1):
            if run[i:i + 2] not in _TOPIC_STOP:
                g.add(run[i:i + 2])
    for w in re.findall(u'[ァ-ヺー]{3,}', title or ''):
        if w not in _TOPIC_STOP:
            g.add(w)
    return g


def topic_ids(vids):
    """並び順（伸び順）に見て、動画ID -> 話題の番号 を返す。先に出た動画の話題に寄せる。
    比べる相手は各話題の最初の3本まで（全員と比べると、少しずつずれて別の話題まで飲み込む）。"""
    clusters, out = [], {}
    for v in vids:
        g = topic_grams(v.get('title', ''))
        hit = None
        for n, members in enumerate(clusters):
            if any(len(g & m) >= TOPIC_SHARE for m in members[:3]):
                hit = n
                break
        if hit is None:
            clusters.append([g])
            hit = len(clusters) - 1
        else:
            clusters[hit].append(g)
        out[v['videoId']] = hit
    return out


def build_channel_shelf(cands, cfg, now, want=LIST_N, skip_top=frozenset()):
    """チャンネルの新着の候補 -> 棚（vids, info）。

    並び: 経過時間あたりの再生数 views/(経過時間h + NEWS_TIME_BASE_H) の大きい順。min_views 未満は外す。
    同じチャンネルは per_channel 本まで。ベスト3は別チャンネルかつ top3_hours 以内から。足りなければ max_hours、
    それでも足りなければ fill_hours まで広げる（広げた事実は info['widened'] で返し、棚の説明とログに出す）。
    棚が want 本に満たない時は、max_hours→fill_hours へ窓を広げて数を稼ぐ。
    skip_top は連日居座り・出ずっぱりの動画（ベスト3には選ばず、4位以下には残す）。
    """
    ng = _ng_re(cfg.get('ng_title'))
    top_h = float(cfg.get('top3_hours', 24))
    max_h = float(cfg.get('max_hours', 48))
    fill_h = float(cfg.get('fill_hours', max_h))
    per = int(cfg.get('per_channel', 4))
    minv = int(cfg.get('min_views', 0))
    # 題名にこの語が無い動画は外す（例: 旅行の作り手が上げた、日本と関係ない雑談）。設定が無ければ何もしない
    req = _ng_re([cfg['require_title']]) if cfg.get('require_title') else None
    per_topic = int(cfg.get('per_topic', 0))        # 同じ話題を何本まで並べるか（0=数えない）
    ok = []
    for v in cands:
        h = hours_since(v, now)
        if h is None or v.get('views', 0) < minv or v.get('live'):
            continue
        if ng and ng.search(v.get('title', '')):
            continue
        if req and not req.search(v.get('title', '')):
            continue
        v['_h'] = h
        v['_rate'] = v['views'] / (h + NEWS_TIME_BASE_H)
        ok.append(v)
    ok = dedupe_titles(sorted(ok, key=lambda x: -x['_rate']))
    topic = topic_ids(ok) if per_topic else {}
    over = []                                       # 同じ話題の上限からあふれた動画（消さない）

    def within(limit):
        lst0 = cap_channel([v for v in ok if v['_h'] <= limit], per)
        if not per_topic:
            return lst0
        cnt, kept = {}, []
        del over[:]
        for v in lst0:
            t = topic[v['videoId']]
            if cnt.get(t, 0) >= per_topic:
                over.append(v)
                continue
            cnt[t] = cnt.get(t, 0) + 1
            kept.append(v)
        return kept

    win = max_h
    lst = within(win)
    if len(lst) < want and fill_h > win:
        win = fill_h
        lst = within(win)
    top, used, used_topic = [], set(), set()
    lim_used = top_h
    for lim in (top_h, max_h, win):
        for v in lst:
            if len(top) >= 3:
                break
            t = topic.get(v['videoId'])
            if (v['_h'] <= lim and v['videoId'] not in skip_top and v['channelTitle'] not in used
                    and (t is None or t not in used_topic)):     # ベスト3は別チャンネル・別の話題から
                top.append(v)
                used.add(v['channelTitle'])
                used_topic.add(t)
        lim_used = lim
        if len(top) >= 3:
            break
    if len(top) < 3:                                # 居座り・チャンネル重複を許してでも3枚は埋める
        for v in lst:
            if len(top) >= 3:
                break
            if v not in top:
                top.append(v)
    rest = [v for v in lst if v not in top]
    out = (top + rest)[:want]
    if len(out) < want and over:
        # 話題の上限で外した分は、棚が埋まらない日だけ末尾に戻す（棚を痩せさせない）
        out = out + over[:want - len(out)]
    if per_topic and over:
        print('   └ 同じ話題は%d本まで: %d本を後ろへ回した' % (per_topic, len(over)))
    top_max = max([v['_h'] for v in out[:3]] or [0])
    info = {'window_h': win, 'top_limit_h': lim_used, 'top_max_h': top_max,
            'widened': lim_used > top_h or win > max_h,
            'eligible': len(ok), 'listed': len(lst)}
    for v in out:
        v.pop('_rate', None)
        v['hours'] = round(v.pop('_h'), 1)          # 台帳に残す（監視が「ベスト3の最古は何時間か」を読む）
    for v in cands:                                  # 選ばれなかった候補に作業用の値を残さない
        v.pop('_rate', None)
        v.pop('_h', None)
    return out, info


def trending_tail(cfg, have_ids, now):
    """棚の末尾にだけ足す、カテゴリ急上昇の動画（局の動画より前には出さない）。公開 tail_hours 以内・
    釣り語なし・横長・70秒超だけ。YouTube の並びのまま・同じチャンネルは2本まで。取れなければ空。"""
    cat = cfg.get('tail_category')
    if not cat:
        return []
    try:
        vids = category_videos([cat], None)
    except Exception as e:
        print('   └ 急上昇(カテゴリ%s)は取得できず: %s' % (cat, str(e)[:60]))
        return []
    bait = _ng_re(list(BAIT_WORDS) + list(cfg.get('ng_title') or []))
    lim = float(cfg.get('tail_hours', 48))
    out = []
    for v in vids:
        h = hours_since(v, now)
        if h is None or h > lim or v['videoId'] in have_ids or v.get('live'):
            continue
        if bait and bait.search(v.get('title', '')):
            continue
        out.append(v)
    return cap_channel(out, 2)


def channel_shelf_route(key, skip_top=frozenset(), now=None):
    """JP/EN 共通。sources の設定で1つの棚を作り、(vids, pool, how) を返す。例外は呼び出し側が受ける。
    pool は newhist（履歴）に残す候補全部。how は読者向けの説明（実際に使った窓を必ず出す）。"""
    cfg = source_cfg(key)
    now = now or _utcnow()
    since = max(float(cfg.get('max_hours', 48)), float(cfg.get('fill_hours', 0)))
    cands = channel_pool(cfg, since, now)
    merged = 0
    for cat in cfg.get('merge_categories') or []:    # カテゴリ急上昇を候補へ混ぜる（エンタメ棚・音楽棚）
        try:
            # merge_region … 急上昇を取る地域（英語版 J-Music は日本の急上昇。書かなければエディションの地域）
            extra = category_videos([cat], None, region=cfg.get('merge_region'))
        except Exception as e:
            print('   └ 急上昇(カテゴリ%s)は取得できず: %s' % (cat, str(e)[:60]))
            continue
        have = set(v['videoId'] for v in cands)
        for v in extra:
            if v['videoId'] not in have:
                cands.append(v)
                merged += 1
    if EDITION == 'en' and not cfg.get('any_language'):
        # any_language … 題名の言語で外さない棚（英語版 J-Music。日本の曲は日本語の題名のまま出す方針＝
        # 以前の jmusic_videos() も言語では外していなかった。2026-11-29）
        cands = filter_lang(cands, key)
    pool = list(cands)
    vids, info = build_channel_shelf(cands, cfg, now, skip_top=skip_top)
    nt = 0
    if cfg.get('tail_category') and len(vids) < LIST_N:
        tail = trending_tail(cfg, set(v['videoId'] for v in vids), now)[:LIST_N - len(vids)]
        for v in tail:
            v['hours'] = round(hours_since(v, now) or 0, 1)
        vids = vids + tail
        nt = len(tail)
    n_ch = len(cfg['channels'])
    if EDITION == 'jp':
        how = ('選び方: %s（%dチャンネル）の新着・直近%d時間 ／ 並び: 公開からの時間あたりの再生数 ／ ベスト3は公開%d時間以内から'
               % (cfg.get('how_source', '公式チャンネル'), n_ch, int(info['window_h']), int(round(info['top_max_h']))))
        if info['widened']:
            how += '（公開%d時間以内では3本そろわなかったため、広げています）' % int(cfg.get('top3_hours', 24))
        if nt:
            how += ' ／ 末尾%d本はYouTubeのニュース急上昇（公開%d時間以内）' % (nt, int(cfg.get('tail_hours', 48)))
        if merged:
            how += ' ／ YouTubeのカテゴリ急上昇も候補に混ぜています'
    else:
        how = ('source: %s (%d channels), uploads from the last %d hours / order: views per hour since upload / '
               'top 3 published within %d hours'
               % (cfg.get('how_source', 'official channels'), n_ch, int(info['window_h']), int(round(info['top_max_h']))))
        if info['widened']:
            how += ' (widened from %dh because fewer than 3 videos qualified)' % int(cfg.get('top3_hours', 24))
        if merged:
            # 2026-11-29 英語版 J-Music: 急上昇も候補に混ぜた事実を英語で書く（日本語版の上の行と同じ考え）
            how += " / YouTube's trending chart is mixed into the candidates"
    print('   └ 棚%s: 候補%d→条件通過%d→採用%d本・ベスト3最古%.1fh・窓%dh%s（検索0回）'
          % (key, len(pool), info['eligible'], len(vids), info['top_max_h'], int(info['window_h']),
             '・広げた' if info['widened'] else ''))
    if not vids:
        raise RuntimeError('チャンネルの新着から1本も作れず')
    if len(vids) < LIST_N:
        # 足りない日は足りないまま出し、本数を必ず残す（検索で水増ししない。最上位ルール(-0.4)＝減った事実を黙らせない）
        print('   └ ⚠️ %s は%d本しか作れず（目標%d本・足りない%d本）' % (key, len(vids), LIST_N, LIST_N - len(vids)))
    return vids, pool, how


# 🆕 2026-11-28 英語版の既存の棚（Anime/Travel/Food）に「信頼できる作り手の新着」を先に混ぜる。
def channel_boost(key, skip_top=frozenset(), now=None):
    """EN の Anime/Travel/Food 用。sources の新着を伸び順に boost_max 本まで返す。取れなければ []。"""
    cfg = source_cfg(key)
    if not cfg:
        return []
    now = now or _utcnow()
    try:
        cands = channel_pool(cfg, float(cfg.get('max_hours', 240)), now)
    except Exception as e:
        print('   └ boost取得失敗 %s: %s' % (key, str(e)[:80]))
        return []
    cands = filter_lang(cands, key)
    ng = TOPIC_EXCLUDE_EN.get(key)
    if ng:                                           # 棚の除外語（fanmade / tutorial 等）は新着にも同じく掛ける
        cands = [v for v in cands if not any(w in v.get('title', '').lower() for w in ng)]
    c2 = dict(cfg, top3_hours=cfg.get('top3_hours', cfg.get('max_hours', 240)))   # 先頭3枚はなるべく新しいものから
    vids, info = build_channel_shelf(cands, c2, now, want=int(cfg.get('boost_max', 10)), skip_top=skip_top)
    print('   └ 新着boost %s: %d本（窓%dh・最古%.0fh）' % (key, len(vids), int(info['window_h']), info['top_max_h']))
    return vids


# ---------------------------------------------------------------- 更新の計画（フル / ニュースだけ / 何もしない）
# 🚨 2026-11-28: GitHub の cron は数時間遅れる（指定 03:17 → 実際の発火 10:45〜13:00 JST・6〜7.5時間遅れ）。
#    以前は「前回から6時間以内なら何もしない」だったので、遅れた1回が当日の唯一の更新になり、朝に開くと昨日の棚だった。
#    → cron を30分おきにして、**日付と時刻**で決める。遅延が何時間あっても、04:00 JST を過ぎて最初に発火した回が
#      その日のフルビルド＝1日1回（前日比・streak・新顔の意味を保つ）。残りの回はニュースだけを軽く取り直す。
FULL_FROM_HOUR = 4          # この時刻(JST)以降で、今日のフルビルドがまだ無ければフルビルド
NEWS_FROM_HOUR = 6          # ニュースだけの更新をしてよい時間帯の始まり（終わりは24時）
NEWS_GAP_H = 2.5            # 前回のニュース更新からこの時間以上あいたらニュースだけ更新


def plan_run(now_jst, prev_updated, prev_news_updated, force=False):
    """'full' / 'news' / 'skip' を返す。now_jst は JST の naive datetime。
    prev_updated=最後のフルビルド('YYYY-MM-DD HH:MM')・prev_news_updated=最後のニュース更新（無ければ prev_updated 扱い）。"""
    if force or not prev_updated:
        return 'full'
    today = now_jst.strftime('%Y-%m-%d')
    if prev_updated[:10] != today and now_jst.hour >= FULL_FROM_HOUR:
        return 'full'
    if now_jst.hour >= NEWS_FROM_HOUR:
        try:
            last = datetime.datetime.strptime((prev_news_updated or prev_updated)[:16], '%Y-%m-%d %H:%M')
            if (now_jst - last).total_seconds() / 3600.0 >= NEWS_GAP_H:
                return 'news'
        except Exception:
            return 'news'                            # 時刻が読めない＝古いとみなして取り直す側へ倒す
    return 'skip'


def finish_shelf(prev, vids, hist, now_str):
    """ニュースだけ更新用: 新しい vids を前の棚(prev)へ差し込んで返す。
    streak・shelf_days・quiet_days・yesterday_ids・new の基準は**動かさない**（同じ日の作り直しと同じ扱い）。
    今日はじめて出た動画の streak は1、前回から居る動画は前回の値のまま。"""
    prev_streak = dict((v['videoId'], int(v.get('streak') or 1)) for v in (prev.get('videos') or [])[:3])
    for r, v in enumerate(vids, 1):
        v['rank'] = r
        h = hist.get(v['videoId'])
        v['delta'] = (v['views'] - h) if isinstance(h, int) else None
        v.pop('streak', None)
    for v in vids[:3]:
        v['streak'] = prev_streak.get(v['videoId'], 1)
    return dict(prev, videos=vids, asof=now_str, stale=False, carried_days=0)


def news_only():
    """ニュースの棚だけを取り直して描き直す（検索0回・数十ユニット）。JP は news、EN は jpnews。
    他の棚・history.json・pool.json・殿堂入りには1バイトも触らない。--news-only でも、plan_run が 'news' の時も呼ぶ。"""
    if not API_KEY:
        print('FATAL: 環境変数 YT_API_KEY が未設定'); sys.exit(1)
    data = read_json(DATA, None)
    if not data or not data.get('themes'):
        print('FATAL: data.json が読めない/空。ニュースだけの更新は既存の台帳が前提（先にフルビルドが要る）'); sys.exit(1)
    hist = read_json(HIST, {})
    keys = [k for k in NEWS_KEYS if source_cfg(k)]
    now_str = _now_jst().strftime('%Y-%m-%d %H:%M')
    done = []
    for key in keys:
        idx = next((i for i, t in enumerate(data['themes']) if t.get('key') == key), None)
        if idx is None:
            print('SKIP news %s: 台帳にその棚が無い（フルビルドで作られる）' % key)
            continue
        prev = data['themes'][idx]
        # 連日居座り: 前回ベスト3で streak が上限に達している動画はベスト3に選ばない
        skip = set(v['videoId'] for v in (prev.get('videos') or [])[:3]
                   if int(v.get('streak') or 1) >= TOP3_MAX_STREAK)
        try:
            vids, pool, how = channel_shelf_route(key, skip_top=skip)
        except Exception as e:
            # 取れなかった日は前の棚のまま（壊れた棚を書かない）。ただし握り潰さず出す
            print('NG news %s: %s（前の棚のまま）' % (key, str(e)[:120]))
            continue
        th = finish_shelf(prev, vids, hist, now_str)
        th['how'] = how
        base = prev.get('yesterday_ids')
        if base is not None:                         # 新顔の基準は前回のまま（昨日の棚に無かった動画に印を付ける）
            base = set(base)
            for v in th['videos']:
                v['new'] = v['videoId'] not in base
            th['new_count'] = sum(1 for v in th['videos'] if v.get('new'))
        data['themes'][idx] = th
        done.append('%s(%d本・ベスト3 %s)' % (key, len(vids), '/'.join('%.0fh' % (v.get('hours') or 0) for v in vids[:3])))
    if not done:
        # 1つも取り直せなかった回は台帳を書かない。news_updated だけ進めると「更新した」ように見え、
        # 監視（6時間以上あいたら知らせる）が効かなくなる。次の回（30分後）がもう一度試す。
        print('NEWS-ONLY 更新=なし（台帳は書かない・news_updated は進めない）')
        return
    data['news_updated'] = now_str
    write_json(DATA, data)
    size = render_en(data) if EDITION == 'en' else render(data, load_hof())
    print('NEWS-ONLY 更新=%s bytes=%d news_updated=%s' % (done or 'なし', size, now_str))


# ---------------------------------------------------------------- 殿堂入り

def hof_videos(queries, dur):
    """そのジャンルの「歴代」再生数トップを返す。

    theme_videos() との違いは publishedAfter を付けないことだけ。
    付けない = order=viewCount がそのまま歴代ランキングになる。
    毎日のタブは直近90日に絞ってあるので、ここが「古いけど強い動画」の受け皿になる。
    """
    ids = []
    for q in queries:
        for vid in search_ids(q, dur):          # 期間指定なし＝歴代
            if vid not in ids:
                ids.append(vid)
    vids = spread_top3(cap_channel(dedupe_titles(sorted(hydrate(ids), key=lambda x: -x['views']))))
    return vids[:LIST_N]


def load_hof():
    """殿堂入りキャッシュを読む。壊れていても落とさず空で返す（毎日の更新を止めない）。"""
    return read_json(HOF, {}).get('themes', {}) or {}


def hof_age(entry):
    """キャッシュ1件の古さ(日)。日付が壊れていたら「とても古い」扱いにして先に更新させる。

    🚨 2026-08-27: 以前は強制更新したいエントリの updated に '2000-01-01' を書いていたが、
       その値が画面の「集計時点」にそのまま出て『26年前のランキング』に見えていた。
       目印は表示に使わない 'force' キーで持ち、updated には本当の取得日だけを入れる。
    """
    if entry.get('force'):
        return 9999
    try:
        y, m, d = [int(x) for x in entry.get('updated', '2000-01-01').split('-')]
        return (datetime.date.today() - datetime.date(y, m, d)).days
    except Exception:
        return 9999


def refresh_hof(cache, allow):
    """古い順に allow ジャンルだけ殿堂入りを取り直す。

    🚨 1件でも失敗したら **その1件だけ諦めて古いキャッシュを残す**。
       殿堂入りは「あれば嬉しい」情報で、これが原因で毎日の更新を止めてはいけない。
    """
    if allow <= 0:
        print('殿堂入り: 今日は更新しない（検索クォータ温存）')
        return cache, []
    todo = sorted(THEMES, key=lambda t: -hof_age(cache.get(t[0], {})))
    done = []
    for key, label, queries, dur, _note in todo:
        if len(done) >= allow:
            break
        age = hof_age(cache.get(key, {}))
        if age < HOF_MAX_AGE_DAYS and cache.get(key, {}).get('videos'):
            break                                # 以降はもっと新しい＝更新不要
        try:
            vids = hof_videos(queries, dur)
        except Exception as e:
            print('   └ NG 殿堂入り %s: %s（前のキャッシュを残す）' % (label, str(e)[:120]))
            continue
        if not vids:
            print('   └ NG 殿堂入り %s: 0本（前のキャッシュを残す）' % label)
            continue
        for r, v in enumerate(vids, 1):
            v['rank'] = r
            v.pop('delta', None)                 # 歴代に前日比は意味がないので持たない
        cache[key] = {'updated': datetime.date.today().isoformat(), 'videos': vids}  # force は落とす
        done.append(label)
        print('   └ 殿堂入り更新 %s (%d本・前回から%s日)' % (label, len(vids),
              '初回' if age >= 9999 else age))
    return cache, done


def save_hof(cache):
    write_json(HOF, {'updated': datetime.date.today().isoformat(), 'themes': cache})


# ---------------------------------------------------------------- 描画

# 🆕 2026-11-28 うっちーPの歌タブは、題名が「#歌#作詞作曲「…」作詞：うっちー」のようにハッシュタグ群から始まる。
#    英語版では20本とも日本語＋ハッシュタグ始まりで、読めない・探せないので、**表示だけ**先頭のハッシュタグ群を落とす。
#    台帳(data.json)の title は変えない（YouTube上の本当の題名のまま持つ）。
_LEAD_TAGS = re.compile(r'^(?:\s*[#＃][^\s#＃「『（(【\[]*)+\s*')


def strip_lead_tags(t):
    out = _LEAD_TAGS.sub('', t or '', count=1)
    return out if out.strip() else (t or '')            # 全部ハッシュタグの題名は、そのまま出す（空にしない）


def _ttl(v, strip=False):
    return strip_lead_tags(v['title']) if strip else v['title']


_ref_utc = None         # 「公開から○時間」の基準時刻。棚を作った時刻(asof)に揃える（render_only でも数字が動かない）


def _jst_to_utc(s):
    try:
        t = datetime.datetime.strptime((s or '')[:16], '%Y-%m-%d %H:%M') - datetime.timedelta(hours=9)
        return t.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None



def big(n):
    """1,234,567 -> 123万回。日本語の桁感で一瞬で読めるようにする。"""
    if n >= 100000000:
        return str(round(n / 100000000.0, 1)) + '億回'
    if n >= 10000:
        return format(int(n / 10000), ',') + '万回'
    return format(n, ',') + '回'


def commentary(v):
    """再生数と経過日数から事実ベースの一言を生成する（推測は書かない）。
    🆕 2026-11-28: 公開の時刻(pubTs)があり48時間未満なら「公開から○時間で…」と時間で出す
    （publishedAt は日付だけなので、公開3時間のニュースが「公開から1日」になっていた）。"""
    h = hours_since(v, _ref_utc)
    if h is not None and h < 48:
        hh = max(1, int(h))
        s = ('公開から' + str(hh) + '時間で' + big(v['views']) + '。1時間あたり約' +
             format(int(v['views'] / max(1.0, h)), ',') + '回のペースです。')
        d = v.get('delta')
        if isinstance(d, int) and d > 0:
            s += ' 前日から+' + format(d, ',') + '回。'
        return s
    try:
        y, m, dd = [int(x) for x in v['publishedAt'].split('-')]
        days = max(1, (datetime.date.today() - datetime.date(y, m, dd)).days)
    except Exception:
        days = 1
    yrs = days / 365.0
    span = (str(round(yrs, 1)) + '年') if yrs >= 1 else (str(days) + '日')
    s = '公開から' + span + 'で' + big(v['views']) + '。1日あたり約' + format(int(v['views'] / days), ',') + '回のペースです。'
    d = v.get('delta')
    if isinstance(d, int) and d > 0:
        s += ' 前日から+' + format(d, ',') + '回。'
    elif isinstance(d, int) and d < 0:
        s += ' 前日から' + format(d, ',') + '回。'
    return s


def card(v, strip=False):
    medal = ['gold', 'silver', 'bronze'][v['rank'] - 1]
    return ('<a class="card ' + medal + '" href="https://www.youtube.com/watch?v=' + html.escape(v['videoId']) +
            '" target="_blank" rel="noopener">'
            '<div class="tw"><img loading="lazy" src="' + html.escape(v['thumb']) + '" alt="">'
            '<span class="rk">' + str(v['rank']) + '</span>'
            '<span class="dur">' + html.escape(v['duration']) + '</span>'
            + ('<span class="newb">NEW</span>' if v.get('new') else '') + '</div>'
            '<div class="mt"><p class="ch">' + html.escape(v['channelTitle']) + '</p>'
            '<h3>' + html.escape(_ttl(v, strip)) + '</h3>'
            '<p class="vw">' + big(v['views']) + '</p>'
            '<p class="cm">' + html.escape(commentary(v)) + '</p>'
            '<span class="btn">YouTubeで見る →</span></div></a>')


def delta_html(v):
    """前日比の表示。増・減・変化なし・データ無しを取り違えないようにする。

    🚨 以前は `if v.get('delta')` の1本で、マイナスの日に「+-1,234」と出たうえ
       上昇の緑が当たっていた。0（伸びていない）と None（測れていない）も同じ「—」だった。
    """
    d = v.get('delta')
    if not isinstance(d, int):
        return '<span class="flat">—</span>'
    if d > 0:
        return '<span class="up">+' + format(d, ',') + '</span>'
    if d < 0:
        return '<span class="down">−' + format(abs(d), ',') + '</span>'
    return '<span class="flat">±0</span>'


def row(v, strip=False):
    delta = delta_html(v)
    return ('<a class="row" href="https://www.youtube.com/watch?v=' + html.escape(v['videoId']) +
            '" target="_blank" rel="noopener">'
            '<span class="n">' + str(v['rank']) +
            ('<i class="newr">NEW</i>' if v.get('new') else '') + '</span>'
            '<span class="rtw"><img loading="lazy" src="' + html.escape(v['thumb']) + '" alt="">'
            '<i>' + html.escape(v['duration']) + '</i></span>'
            '<span class="ri"><b>' + html.escape(_ttl(v, strip)) + '</b>'
            '<em>' + html.escape(v['channelTitle']) + '</em></span>'
            '<span class="rs"><u>' + format(v['views'], ',') + '</u>'
            '<i>前日比 ' + delta + '</i><i>コメント ' + format(v['comments'], ',') + '</i></span></a>')


def feature(p, strip=False):
    """タブ先頭の「まず観る1本」枠。横長サムネ＋説明の1枚もの。
    ランキングとは別枠にしてあるので、再生数の順位を偽らずに入口動画を見せられる。"""
    return ('<a class="feat" href="https://www.youtube.com/watch?v=' + html.escape(p['videoId']) +
            '" target="_blank" rel="noopener">'
            '<span class="ftw"><img loading="lazy" src="' + html.escape(p['thumb']) + '" alt="">'
            '<i>' + html.escape(p['duration']) + '</i></span>'
            '<span class="fmt"><em>' + html.escape(p['lead']) + '</em>'
            '<b>' + html.escape(_ttl(p, strip)) + '</b>'
            '<span class="fnote">' + html.escape(p['note']) + '</span>'
            '<span class="fviews">▶ ' + big(p['views']) + '</span></span></a>')


def hrow(v, rank):
    """殿堂入り用の1行。歴代ランキングに前日比は意味がないので、代わりに公開日を出す。"""
    return ('<a class="row hof" href="https://www.youtube.com/watch?v=' + html.escape(v['videoId']) +
            '" target="_blank" rel="noopener">'
            '<span class="n">' + str(rank) + '</span>'
            '<span class="rtw"><img loading="lazy" src="' + html.escape(v['thumb']) + '" alt="">'
            '<i>' + html.escape(v['duration']) + '</i></span>'
            '<span class="ri"><b>' + html.escape(v['title']) + '</b>'
            '<em>' + html.escape(v['channelTitle']) + '</em></span>'
            '<span class="rs"><u>' + format(v['views'], ',') + '</u>'
            '<i>公開 ' + html.escape(v.get('publishedAt', '')) + '</i>'
            '<i>コメント ' + format(v.get('comments', 0), ',') + '</i></span></a>')


def tab_btn(key, label, group):
    return ('<button class="tab" data-g="' + group + '" data-t="' + key + '">' +
            html.escape(label) + '</button>')


def pane(pid, on, inner):
    return '<section class="pane' + (' on' if on else '') + '" id="' + pid + '">' + inner + '</section>'


def today_pane(t, on):
    """上の段の中身＝そのジャンルの「今日のベスト3」。

    🚨 ここは総再生数の“ベスト”ではなく **その日いちばん伸びたもの** を並べている。
       総再生数順にすると昔から強い動画が何日も居座り、下の段(殿堂入り)と
       同じ顔ぶれになって段を分けた意味が消えるため（内田さん指摘 2026-08-26）。
    """
    global _ref_utc
    _ref_utc = _jst_to_utc(t.get('asof'))        # 「公開から○時間」は棚を作った時刻を基準にする
    vids = t['videos']
    stale = ('<br><small>※ ' + html.escape(t.get('asof', '')) +
             ' 時点のままです（本日の取得に失敗したため）</small>') if t.get('stale') else ''
    pin = feature(t['pinned']) if t.get('pinned') else ''
    how = ('<br><small>' + html.escape(t['how']) + '</small>') if t.get('how') else ''
    rest = ''
    if len(vids) > 3:
        rest = ('<h3 class="rh">今日の 4位〜' + str(len(vids)) + '位</h3>'
                '<div class="rows">' + ''.join(row(v) for v in vids[3:]) + '</div>')
    nc = t.get('new_count')
    if nc is None:
        newline = ''
    elif nc:
        newline = '<p class="newline">🆕 今日の新顔 <b>' + str(nc) + '本</b>／' + str(len(vids)) + '本</p>'
    else:
        newline = '<p class="newline"><span class="flat">きょうは昨日と同じ顔ぶれです</span></p>'
    head = ('<div class="lead"><span class="lbadge">今日</span>'
            '<h2>' + html.escape(t['label']) + ' ベスト3</h2>'
            '<p>' + html.escape(t['note']) + how + stale + '</p>' + _hl_html(t, 'ja') + newline + '</div>')
    return pane('p-today-' + t['key'], on,
                head + pin + '<div class="top3">' + ''.join(card(v) for v in vids[:3]) + '</div>' + rest)


def asof_label(entry):
    """「集計時点」に出してよい日付だけを返す。おかしな値は日付を出さない。

    未来日・パース不能・極端に古い値をそのまま出すと、実データが新しいのに
    『何年も前のランキング』に見えてしまう（2026-08-27 実際に 2000-01-01 が出た）。
    """
    u = (entry or {}).get('updated', '')
    try:
        d = datetime.date(*[int(x) for x in u.split('-')])
    except Exception:
        return '取得中'
    today = datetime.date.today()
    if d > today or (today - d).days > 60:
        return '取得中'
    return u


def hof_pane(key, label, entry, on):
    """下の段の中身＝そのジャンルの殿堂入り（歴代の再生回数トップ）。

    見出しに本数を「20」と決め打ちしない。除外が効いて19本になる日があるため、
    実際の本数をそのまま書く（内田さん指摘 2026-08-26）。
    """
    # キャッシュは取得当時の並びなので、表示のたびにベスト3のチャンネル重複だけ直す。
    # （spread_top3 を入れる前に取った分にも効かせるため。4位以下の順位は動かさない）
    vids = spread_top3(list((entry or {}).get('videos') or []))
    for i, v in enumerate(vids, 1):
        v['rank'] = i
    n = len(vids)
    head = ('<div class="lead"><span class="lbadge gold">殿堂入り</span>'
            '<h2>' + html.escape(label) + ' 歴代ベスト' + (str(n) if n else '') + '</h2>'
            '<p>公開日を問わない、これまででいちばん再生された動画です。ここは毎日は変わりません。</p></div>')
    if not vids:
        return pane('p-hof-' + key, on, head +
                    '<p class="hnote">この棚はまだ集計中です。1日' + str(HOF_PER_RUN) + 'ジャンルずつ順番に集めているので、'
                    '数日以内にここへ入ります。</p>')
    body = '<div class="top3">' + ''.join(card(v) for v in vids[:3]) + '</div>'
    if n > 3:
        body += ('<h3 class="rh gold">4位〜' + str(n) + '位</h3><div class="rows">' +
                 ''.join(hrow(v, i) for i, v in enumerate(vids[3:], 4)) + '</div>')
    body += '<p class="hnote">集計時点: ' + html.escape(asof_label(entry)) + '</p>'
    return pane('p-hof-' + key, on, head + body)


def own_pane(t, on):
    """左右のうち右側の大ボタンの中身。歌は順位がほとんど動かないので独立させている。"""
    if not t:
        return ''
    vids = t['videos']
    pin = feature(t['pinned'], True) if t.get('pinned') else ''
    rows = ('<h3 class="rh own">4位〜' + str(len(vids)) + '位</h3><div class="rows">' +
            ''.join(row(v, True) for v in vids[3:]) + '</div>') if len(vids) > 3 else ''
    head = ('<div class="lead"><span class="lbadge own">うっちーPの歌</span>'
            '<h2>再生回数トップ' + str(len(vids)) + '</h2>'
            '<p>' + html.escape(t['note']) + '</p></div>')
    return pane('p-own-' + t['key'], on,
                head + pin + '<div class="top3">' + ''.join(card(v, True) for v in vids[:3]) + '</div>' + rows)


def render(d, hofc):
    """内田さんの手描きイメージ通りのナビを組む（2026-08-26）。

        [ 総合 ]  | 今日のベスト3 | 飯うま かわいい … |  [ うっちーPの歌 ]
                  | 殿堂入り      | 飯うま かわいい … |

    ・総合とうっちーPの歌は左右に同じ幅の大ボタンで置き、2段のどちらにも属さない
      （総合＝当日の急上昇しか存在しない／歌＝順位がほとんど動かない、で性質が違う）
    ・中央の2段はそれぞれ枠で囲って区切る。同じジャンル名が上下に並ぶので、
      どちらの段を押したかで出るものが変わるのが直感的に分かる
    ・中身は1面だけ出す。上下を同時に開くと縦に長くなりすぎるため
    """
    themes = {t['key']: t for t in d['themes']}
    # ジャンル名を変えた日でも、台帳に残る古いラベルではなく今の定義を使う
    for _k, _l, _q2, _d2, _n2 in THEMES:
        if _k in themes:
            themes[_k] = dict(themes[_k], label=_l, note=_n2)
    genres = [(k, l) for (k, l, _q, _dur, _n) in THEMES if k in themes]

    mega_t = ('<button class="tab mega mtrend on" data-g="today" data-t="trend">'
              '<span class="mtag">今日</span><b>総合</b>'
              '<i>いま日本で伸びてる<br>ベスト20</i>'
              '<span class="mcta">見る →</span></button>') if 'trend' in themes else ''
    mega_o = ('<button class="tab mega mown" data-g="own" data-t="' + OWN_KEY + '">'
              '<span class="mtag">オリジナル</span><b>' + html.escape(OWN_LABEL) + '</b>'
              '<i>作詞はぜんぶ本人</i>'
              '<span class="mcta">聴く →</span></button>') if OWN_KEY in themes else ''

    # 列数はジャンル数の半分（切り上げ）。こうすると何ジャンルに増減しても
    # 広い画面では必ず「2段ちょうど」に収まる（内田さん指定 2026-08-26）。
    cols = max(1, -(-len(genres) // 2))
    def btns(group):
        return ('<div class="tabs" style="--cols:' + str(cols) + '">' +
                ''.join(tab_btn(k, SHORT_LABEL.get(k, l), group) for k, l in genres) + '</div>')
    r_today = ('<div class="tabrow today">'
               '<span class="rowlabel"><b>今日のベスト3</b><i>毎日入れ替わる</i></span>'
               + btns('today') + '</div>')
    r_hof = ('<div class="tabrow hof">'
             '<span class="rowlabel"><b>殿堂入りベスト' + str(LIST_N) + '</b>'
             '<i>歴代ぜんぶから</i></span>'
             + btns('hof') + '</div>')

    nav = ('<div class="navwrap">' + mega_t +
           '<div class="rowsbox">' + r_today + r_hof + '</div>' + mega_o + '</div>')

    panes = []
    if 'trend' in themes:
        panes.append(today_pane(themes['trend'], True))
    for k, _l in genres:
        panes.append(today_pane(themes[k], False))
    for k, l in genres:
        panes.append(hof_pane(k, l, hofc.get(k), False))
    panes.append(own_pane(themes.get(OWN_KEY), False))

    body = nav + '<div class="panes">' + ''.join(panes) + '</div>'
    tpl = open(os.path.join(HERE, 'template.html'), encoding='utf-8').read()
    # 🆕 日別ページを先に作り直し、その結果(直近7日のリンク)を本体のフッター上へ入れる。失敗しても本体は出す
    tpl = tpl.replace('__PAST__', _day_pass(d, 'ja'))
    # フッターの説明文は定数から埋める。文言と実装が食い違うと「表示の嘘」になる
    # （2026-09-02 まで「直近90日」「1日2ジャンル」と、とっくに変わった数字が残っていた）。
    hof_cycle = -(-len(THEMES) // max(1, HOF_PER_RUN))
    # ヘッダーの「きょうの新顔」合計。新顔を数えられた棚が1つも無い日（初日・同日の作り直し）は出さない
    _known = [t for t in d['themes'] if t.get('new_count') is not None]
    # 更新時刻は「9/3 03:20」の形で頭に出す。毎日来る人が最初に確かめるのは「今日のか？」だから。
    try:
        _u = datetime.datetime.strptime(d['updated'][:16], '%Y-%m-%d %H:%M')
        _ut = '%d/%d %s' % (_u.month, _u.day, _u.strftime('%H:%M'))
    except Exception:
        _ut = d.get('updated', '')
    # 🆕 2026-11-28 ニュースは日中に何度か取り直す（news_updated）。時刻だけ出す＝「今のニュースか？」を確かめられる。
    _nt = ''
    try:
        _nu = datetime.datetime.strptime(d['news_updated'][:16], '%Y-%m-%d %H:%M')
        _nt = '　<span class="upd">ニュース更新 ' + _nu.strftime('%H:%M') + '</span>'
    except Exception:
        pass
    newtotal = (('<p class="sub3">🆕 きょうの新顔: 全ジャンルで <b>' +
                 str(sum(t['new_count'] for t in _known)) + '本</b>　<span class="upd">更新 ' + _ut + '</span>' + _nt + '</p>')
                if _known else '<p class="sub3"><span class="upd">更新 ' + _ut + '</span>' + _nt + '</p>')
    out = (tpl.replace('__BODY__', body).replace('__UPD__', d['updated']).replace('__NEWTOTAL__', newtotal)
              .replace('__T_HOT__', str(HOT_TIERS[0])).replace('__C_HOT__', str(HOT_TIERS[-1]))
              .replace('__T_NORM__', str(NORMAL_TIERS[0])).replace('__C_NORM__', str(NORMAL_TIERS[-1]))
              .replace('__STREAK__', str(TOP3_MAX_STREAK)).replace('__HOF_PER_RUN__', str(HOF_PER_RUN))
              .replace('__HOF_CYCLE__', str(hof_cycle)).replace('__HOT_FILL__', str(HOT_FILL_DAYS))
              .replace('__FILL__', str(FILL_DAYS))
              .replace('__SHELF__', str(SHELF_MAX_DAYS)).replace('__HOT_SHELF__', str(HOT_SHELF_MAX_DAYS)))
    with open(INDEX + '.tmp', 'w', encoding='utf-8') as f:
        f.write(out)
        f.flush()
        os.fsync(f.fileno())
    os.replace(INDEX + '.tmp', INDEX)
    return len(out.encode('utf-8'))


def write_sitemap():
    """lastmod を当日に更新する。毎日更新されるサイトだと検索エンジンに伝えるため、
    ここが古いままだとクロール頻度が落ちる。"""
    if EDITION != 'en':
        # 🆕 ルートの sitemap.xml は日別ページも含めて、置いてあるファイルから作る（日別ページの無い日は従来と同じ1URL）
        try:
            write_root_sitemap()
            return
        except Exception as e:
            print('NG ルートsitemap: %s（従来の1URLで書く）' % repr(e)[:100])
    today = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)).strftime('%Y-%m-%d')
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           '  <url>\n'
           '    <loc>' + SITE_URL + '</loc>\n'
           '    <lastmod>' + today + '</lastmod>\n'
           '    <changefreq>daily</changefreq>\n'
           '    <priority>1.0</priority>\n'
           '  </url>\n'
           '</urlset>\n')
    _sm = SITEMAP
    with open(_sm + '.tmp', 'w', encoding='utf-8') as f:
        f.write(xml)
    os.replace(_sm + '.tmp', _sm)


# ---------------------------------------------------------------- 描画(EN)
# JP版の render()/card()/row() 等は一切変更しない。英語版はここから下の別関数だけを使う。

def big_en(n):
    """1234567 -> '1.2M views'。英語読者向けの桁感。"""
    if n >= 1000000:
        return str(round(n / 1000000.0, 1)) + 'M views'
    if n >= 1000:
        return str(round(n / 1000.0, 1)) + 'K views'
    return format(n, ',') + ' views'


def commentary_en(v):
    """再生数と経過日数から事実ベースの一言を生成する（JP版 commentary() の英語版）。
    公開48時間未満で pubTs があれば時間で出す（JP版と同じ・2026-11-28）。"""
    h = hours_since(v, _ref_utc)
    if h is not None and h < 48:
        hh = max(1, int(h))
        s = 'Published %d hour%s ago — now at %s (about %s/hour).' % (
            hh, '' if hh == 1 else 's', big_en(v['views']), format(int(v['views'] / max(1.0, h)), ','))
        d = v.get('delta')
        if isinstance(d, int) and d > 0:
            s += ' +%s since yesterday.' % format(d, ',')
        return s
    try:
        y, m, dd = [int(x) for x in v['publishedAt'].split('-')]
        days = max(1, (datetime.date.today() - datetime.date(y, m, dd)).days)
    except Exception:
        days = 1
    span = ('%.1f years' % (days / 365.0)) if days >= 365 else ('%d day%s' % (days, '' if days == 1 else 's'))
    s = 'Published %s ago — now at %s (about %s/day).' % (
        span, big_en(v['views']), format(int(v['views'] / days), ','))
    d = v.get('delta')
    if isinstance(d, int) and d > 0:
        s += ' +%s since yesterday.' % format(d, ',')
    elif isinstance(d, int) and d < 0:
        s += ' %s since yesterday.' % format(d, ',')
    return s


def card_en(v, strip=False):
    medal = ['gold', 'silver', 'bronze'][v['rank'] - 1]
    return ('<a class="card ' + medal + '" href="https://www.youtube.com/watch?v=' + html.escape(v['videoId']) +
            '" target="_blank" rel="noopener">'
            '<div class="tw"><img loading="lazy" src="' + html.escape(v['thumb']) + '" alt="">'
            '<span class="rk">' + str(v['rank']) + '</span>'
            '<span class="dur">' + html.escape(v['duration']) + '</span>'
            + ('<span class="newb">NEW</span>' if v.get('new') else '') + '</div>'
            '<div class="mt"><p class="ch">' + html.escape(v['channelTitle']) + '</p>'
            '<h3>' + html.escape(_ttl(v, strip)) + '</h3>'
            '<p class="vw">' + big_en(v['views']) + '</p>'
            '<p class="cm">' + html.escape(commentary_en(v)) + '</p>'
            '<span class="btn">Watch on YouTube →</span></div></a>')


def row_en(v, strip=False):
    delta = delta_html(v)   # 記号ベース(+/-/—)なので言語非依存・JP版の関数をそのまま使う
    return ('<a class="row" href="https://www.youtube.com/watch?v=' + html.escape(v['videoId']) +
            '" target="_blank" rel="noopener">'
            '<span class="n">' + str(v['rank']) +
            ('<i class="newr">NEW</i>' if v.get('new') else '') + '</span>'
            '<span class="rtw"><img loading="lazy" src="' + html.escape(v['thumb']) + '" alt="">'
            '<i>' + html.escape(v['duration']) + '</i></span>'
            '<span class="ri"><b>' + html.escape(_ttl(v, strip)) + '</b>'
            '<em>' + html.escape(v['channelTitle']) + '</em></span>'
            '<span class="rs"><u>' + format(v['views'], ',') + ' views</u>'
            '<i>vs yesterday ' + delta + '</i><i>' + format(v['comments'], ',') + ' comments</i></span></a>')


def feature_en(p, strip=False):
    return ('<a class="feat" href="https://www.youtube.com/watch?v=' + html.escape(p['videoId']) +
            '" target="_blank" rel="noopener">'
            '<span class="ftw"><img loading="lazy" src="' + html.escape(p['thumb']) + '" alt="">'
            '<i>' + html.escape(p['duration']) + '</i></span>'
            '<span class="fmt"><em>' + html.escape(p['lead']) + '</em>'
            '<b>' + html.escape(_ttl(p, strip)) + '</b>'
            '<span class="fnote">' + html.escape(p['note']) + '</span>'
            '<span class="fviews">▶ ' + big_en(p['views']) + '</span></span></a>')


def theme_pane_en(t, on):
    global _ref_utc
    _ref_utc = _jst_to_utc(t.get('asof'))
    strip = t.get('key') == OWN_KEY             # うっちーPの歌は先頭のハッシュタグ群を表示だけ落とす
    vids = t['videos']
    stale = ('<br><small>※ Still showing the ' + html.escape(t.get('asof', '')) +
             ' JST snapshot (today’s fetch failed).</small>') if t.get('stale') else ''
    pin = feature_en(t['pinned'], strip) if t.get('pinned') else ''
    how = ('<br><small>' + html.escape(t['how']) + '</small>') if t.get('how') else ''
    rest = ''
    if len(vids) > 3:
        rest = ('<h3 class="rh">#4 – #' + str(len(vids)) + '</h3>'
                '<div class="rows">' + ''.join(row_en(v, strip) for v in vids[3:]) + '</div>')
    nc = t.get('new_count')
    if nc is None:
        newline = ''
    elif nc:
        newline = '<p class="newline">\U0001f195 New today: <b>' + str(nc) + '</b> of ' + str(len(vids)) + '</p>'
    else:
        newline = '<p class="newline"><span class="flat">Same lineup as yesterday.</span></p>'
    head = ('<div class="lead"><span class="lbadge">TODAY</span>'
            '<h2>' + html.escape(t['label']) + ' — Top 3</h2>'
            '<p>' + html.escape(t['note']) + how + stale + '</p>' + (_hl_html(t, 'en') if t.get('key') != OWN_KEY else '') + newline + '</div>')
    return pane('p-' + t['key'], on,
                head + pin + '<div class="top3">' + ''.join(card_en(v, strip) for v in vids[:3]) + '</div>' + rest)


def render_en(d):
    """Japan Buzz（英語版）のページを組む。JP版の render() とは別関数（内田さん決定に合わせ、
    殿堂入りなし・単一階層・6タブの3列×2段グリッド）。

        [ Anime ][ Travel ][ Food ]
        [ Cute ][ Trending in Japan ][ Ucchii-P's Songs ]

    Anime は主役なので先頭・既定で開く（§8③）。Ucchii-P's Songs は常に最後尾＝
    見つけやすい固定位置に置き、own アクセント色で目立たせる（隅に追いやらない）。
    """
    themes = {t['key']: t for t in d['themes']}
    nav_order = [(k, l) for k, l, _q, _dur, _n in THEMES] + \
                [('jptrend', 'Trending in Japan'), (OWN_KEY, OWN_LABEL)]
    genres = [(k, l) for k, l in nav_order if k in themes]
    default_key = genres[0][0] if genres else ''

    def btn(k, l):
        cls = 'tab'
        if k == default_key:
            cls += ' on'
        if k == OWN_KEY:
            cls += ' ownacc'
        return '<button class="' + cls + '" data-t="' + k + '">' + html.escape(l) + '</button>'

    nav = '<div class="tabs">' + ''.join(btn(k, l) for k, l in genres) + '</div>'
    panes = [theme_pane_en(themes[k], k == default_key) for k, _l in genres]
    body = nav + '<div class="panes">' + ''.join(panes) + '</div>'
    tpl = open(TEMPLATE_FILE, encoding='utf-8').read()
    tpl = tpl.replace('__PAST__', _day_pass(d, 'en'))      # 日別ページ(en/d/)を先に作り直す。失敗しても本体は出す
    _known = [t for t in d['themes'] if t.get('new_count') is not None]
    try:
        _u = datetime.datetime.strptime(d['updated'][:16], '%Y-%m-%d %H:%M')
        _ut = '%d/%d %s JST' % (_u.month, _u.day, _u.strftime('%H:%M'))
    except Exception:
        _ut = d.get('updated', '')
    _nt = ''
    try:
        _nu = datetime.datetime.strptime(d['news_updated'][:16], '%Y-%m-%d %H:%M')
        _nt = '　<span class="upd">News updated ' + _nu.strftime('%H:%M') + ' JST</span>'
    except Exception:
        pass
    newtotal = (('<p class="sub3">\U0001f195 New across every genre today: <b>' +
                 str(sum(t['new_count'] for t in _known)) + '</b>　<span class="upd">Updated ' + _ut + '</span>' + _nt + '</p>')
                if _known else '<p class="sub3"><span class="upd">Updated ' + _ut + '</span>' + _nt + '</p>')
    out = (tpl.replace('__BODY__', body).replace('__UPD__', d['updated']).replace('__NEWTOTAL__', newtotal)
              .replace('__T_NORM__', str(NORMAL_TIERS[0])).replace('__C_NORM__', str(NORMAL_TIERS[-1]))
              .replace('__STREAK__', str(TOP3_MAX_STREAK)).replace('__FILL__', str(FILL_DAYS))
              .replace('__SHELF__', str(SHELF_MAX_DAYS)))
    with open(INDEX + '.tmp', 'w', encoding='utf-8') as f:
        f.write(out)
        f.flush()
        os.fsync(f.fileno())
    os.replace(INDEX + '.tmp', INDEX)
    return len(out.encode('utf-8'))


# ---------------------------------------------------------------- 日別ページ・今日の見どころ（2026-11-28 追加）
# 🆕 なぜ作るか: Search Console が「クロール済み - インデックス未登録」（8月末から・Google に載っているページ0件）。
#    原因は「他人の動画の題名と画像が並んだ1ページ」だけで、自前の文章がほぼ無いこと。
#    (A) 各棚に台帳の事実だけで組んだ2〜4文の「今日の見どころ」を足し、
#    (B) 毎日1枚ずつ残る日別ページ(d/YYYY-MM-DD.html)を足して、日ごとに違う中身のページを増やす。
#    ⚠️ API は1回も呼ばない（今ある台帳 data.json から描くだけ）。
#    ⚠️ 日別ページの失敗で本体(index.html)の更新を止めない（_day_pass は例外を握って print する）。
#    ⚠️ API データの保存は30日まで（規約）＝ DAY_KEEP_DAYS 以上前の日別ページはビルドのたびに消す。
DAY_KEEP_DAYS = 30                       # 日別ページを置く日数（当日を含む）。これ以上古いページは消す（置くのは30枚まで）
SITE_ROOT = 'https://fabas-official.github.io/123tube/'   # SITE_URL は EN 版で書き換わるので別に持つ
_DAY_FILE = re.compile(r'^(\d{4})-(\d{2})-(\d{2})\.html$')
_WD_JA = '月火水木金土日'
_MON_EN = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def _clip(s, n=60):
    """題名を n 文字で切って「…」（見どころ・日別ページ共通）。"""
    s = (s or '').strip()
    return s if len(s) <= n else s[:n].rstrip() + '…'


def _seed(key, date):
    """日付と棚キーから決まる番号。乱数は使わない＝同じ日に作り直しても同じ文になる。"""
    return zlib.crc32((date + '/' + key).encode('utf-8'))


def _rot(seed, slot, variants, ok=None):
    """variants から seed で1つ選ぶ。ok(v) が偽（材料が足りない型）なら次の型へ回す。全部ダメなら None。"""
    n = len(variants)
    start = (seed >> (slot * 4)) % n
    for i in range(n):
        v = variants[(start + i) % n]
        if ok is None or ok(v):
            return v
    return None


def _date_of(s):
    try:
        y, m, d = [int(x) for x in (s or '')[:10].split('-')]
        return datetime.date(y, m, d)
    except Exception:
        return None


def _age(v, ref_utc, ref_date):
    """公開からの経過。48時間未満で pubTs があれば時間、無ければ日数（年）。測れなければ None。
    基準は棚を作った時刻(asof)＝再描画しても同じ数字になる。"""
    h = hours_since(v, ref_utc) if ref_utc else None
    if h is not None and h < 48:
        return ('h', max(1, int(h)))
    p = _date_of(v.get('publishedAt'))
    if p is None or ref_date is None:
        return None
    days = max(1, (ref_date - p).days)
    return ('y', round(days / 365.0, 1)) if days >= 365 else ('d', days)


def _shelf_facts(t):
    """見どころに使ってよい材料だけを台帳から取り出す。推測は入れない。"""
    vids = [v for v in (t.get('videos') or []) if isinstance(v, dict) and v.get('videoId')]
    if not vids:
        return None
    ref_utc = _jst_to_utc(t.get('asof'))
    ref_date = _date_of(t.get('asof'))
    f = {'vids': vids, 'N': len(vids), 'top': vids[0], 'nc': t.get('new_count'),
         'age': _age(vids[0], ref_utc, ref_date), 'chs': len(set(v.get('channelTitle') for v in vids))}
    ds = [v for v in vids if isinstance(v.get('delta'), int) and v['delta'] > 0]
    f['dv'] = max(ds, key=lambda v: v['delta']) if ds else None            # 前日比がいちばん大きい動画
    f['mv'] = max(vids, key=lambda v: v.get('views') or 0)                   # 再生数がいちばん多い動画
    pubs = [_date_of(v.get('publishedAt')) for v in vids[:3]]
    f['pubs'] = pubs if len(pubs) == 3 and all(pubs) else None               # ベスト3の公開日
    return f


def hl_text(t, lang):
    """棚ごとの「今日の見どころ」2〜4文。文の型は棚キー＋日付で決まる番号で選ぶ（lang='ja'|'en'）。
    材料が無い項目（前日比が全部 None・新顔数が無い等）は、その文を出さない（「不明」とは書かない）。"""
    f = _shelf_facts(t)
    if not f:
        return ''
    date = (t.get('asof') or '')[:10]
    sd = _seed(t.get('key', ''), date)
    top, N = f['top'], f['N']
    T = _clip(top.get('title'))
    CH = top.get('channelTitle') or ''
    out = []
    a = f['age']
    nc = f['nc']
    pb = f['pubs']

    def ok4(i):                       # 4文目の型: 0=チャンネル数 1=再生数最多（1位と別の時だけ） 2=ベスト3の公開日
        return not (i == 1 and f['mv']['videoId'] == top['videoId']) and not (i == 2 and not pb)

    if lang == 'ja':
        V = big(top.get('views') or 0)
        if a:
            u = {'h': ('%d時間', '%d時間前'), 'd': ('%d日', '%d日前'), 'y': ('%s年', '%s年前')}[a[0]]
            since, ago = '公開から' + (u[0] % a[1]), u[1] % a[1]
            out.append(_rot(sd, 0, [
                '1位は「%s」（%s）。%sで%sを集めています。' % (T, CH, since, V),
                'いちばん上にあるのは%sの「%s」で、%sで%sです。' % (CH, T, since, V),
                '先頭は「%s」。%sが%sに公開し、再生は%sです。' % (T, CH, ago, V)]))
        else:
            out.append(_rot(sd, 0, ['1位は「%s」（%s）で、再生数は%sです。' % (T, CH, V),
                                    'いちばん上にあるのは%sの「%s」。再生数は%sです。' % (CH, T, V)]))
        if isinstance(nc, int):
            if nc == 0:
                out.append('昨日と同じ顔ぶれです。')
            elif nc >= N:
                out.append(_rot(sd, 1, ['%d本すべてが新顔です。' % N, '昨日の棚になかった動画が%d本、全部入れ替わりました。' % N]))
            else:
                out.append(_rot(sd, 1, ['%d本のうち新顔は%d本です。' % (N, nc),
                                        '昨日の棚になかった動画が%d本入っています。' % nc,
                                        '新顔は%d本、%d本は昨日からの続きです。' % (nc, N - nc)]))
        if f['dv'] and f['dv'].get('videoId') == top.get('videoId'):
            # 1位の動画がいちばん伸びた動画でもある日は、題名をもう一度書かない（同じ長い題名が2文続けて並ぶと読みにくい）
            out.append('この1位の動画が、前日からの伸びでも棚でいちばん（+%s回）です。' % format(f['dv']['delta'], ','))
        elif f['dv']:
            D, d = _clip(f['dv'].get('title')), format(f['dv']['delta'], ',')
            out.append(_rot(sd, 2, ['前日からいちばん伸びたのは「%s」で+%s回です。' % (D, d),
                                    '前日比の伸びは「%s」が最大（+%s回）。' % (D, d),
                                    '「%s」が前日から+%s回と、この棚でいちばん伸びました。' % (D, d)]))
        s4 = [('%d本は%dチャンネルにまたがっています。' % (N, f['chs'])) if f['chs'] < N else ('%d本すべてが別のチャンネルです。' % N),
              '再生数がいちばん多いのは「%s」の%sです。' % (_clip(f['mv'].get('title')), big(f['mv'].get('views') or 0)),
              ('ベスト3の公開日は%s・%s・%sです。' % tuple('%d/%d' % (p.month, p.day) for p in pb)) if pb else '']
        i4 = _rot(sd, 3, [0, 1, 2], ok4)
        if i4 is not None:
            out.append(s4[i4])
        return ''.join(out)
    # ---- English
    V = big_en(top.get('views') or 0)

    def pl(n, w):
        return '%s %s%s' % (n, w, '' if n == 1 else 's')
    if a:
        span = pl(a[1], 'hour') if a[0] == 'h' else (pl(a[1], 'day') if a[0] == 'd' else '%s years' % a[1])
        ago = span + ' ago'
        out.append(_rot(sd, 0, [
            'No. 1 is “%s” by %s, at %s after %s.' % (T, CH, V, span),
            '%s holds the top spot with “%s”: %s, published %s.' % (CH, T, V, ago),
            'Leading the shelf: “%s” (%s) — %s, published %s.' % (T, CH, V, ago)]))
    else:
        out.append(_rot(sd, 0, ['No. 1 is “%s” by %s, at %s.' % (T, CH, V),
                                '%s holds the top spot with “%s” at %s.' % (CH, T, V)]))
    if isinstance(nc, int):
        if nc == 0:
            out.append('Same lineup as yesterday.')
        elif nc >= N:
            out.append('Every one of the %d is new today.' % N)
        else:
            out.append(_rot(sd, 1, ['New today: %d of %d.' % (nc, N),
                                    '%d of the %d videos weren’t on this shelf yesterday.' % (nc, N),
                                    '%d new today; the other %d carry over from yesterday.' % (nc, N - nc)]))
    if f['dv'] and f['dv'].get('videoId') == top.get('videoId'):
        # Same video is No. 1 and the biggest gainer: don't repeat its title.
        out.append('It is also the shelf’s biggest gainer since yesterday (+%s views).' % format(f['dv']['delta'], ','))
    elif f['dv']:
        D, d = _clip(f['dv'].get('title')), format(f['dv']['delta'], ',')
        out.append(_rot(sd, 2, ['Biggest one-day gain: “%s”, up %s views since yesterday.' % (D, d),
                                '“%s” climbed the most since yesterday (+%s views).' % (D, d),
                                '“%s” added %s views since yesterday, more than any other video here.' % (D, d)]))
    if f['chs'] <= 1:
        c0 = 'The videos all come from one channel.'
    elif f['chs'] >= N:
        c0 = 'All %d videos are from different channels.' % N
    else:
        c0 = 'The %d videos come from %d different channels.' % (N, f['chs'])
    s4 = [c0, 'Most viewed on the shelf: “%s” at %s.' % (_clip(f['mv'].get('title')), big_en(f['mv'].get('views') or 0)),
          ('The top three were published %s, %s and %s.' % tuple('%s %d' % (_MON_EN[p.month - 1], p.day) for p in pb)) if pb else '']
    i4 = _rot(sd, 3, [0, 1, 2], ok4)
    if i4 is not None:
        out.append(s4[i4])
    return ' '.join(out)


def _hl_html(t, lang):
    """本体の棚の見出しに入れる <p class="hl">。失敗しても棚は出す（空文字を返す）。"""
    try:
        s = hl_text(t, lang)
        return ('<p class="hl">' + html.escape(s) + '</p>') if s else ''
    except Exception as e:
        print('NG 今日の見どころ(%s %s): %s' % (lang, t.get('key'), repr(e)[:120]))
        return ''


# ---- 日別ページ本体

def _day_dir(lang):
    return os.path.join(HERE, 'en', 'd') if lang == 'en' else os.path.join(HERE, 'd')


def _day_files(lang):
    """置いてある日別ページの日付(date)を古い順で返す（index.html は含めない）。"""
    d = _day_dir(lang)
    out = []
    if os.path.isdir(d):
        for fn in os.listdir(d):
            m = _DAY_FILE.match(fn)
            if m:
                try:
                    out.append(datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
                except ValueError:
                    pass
    return sorted(out)


def _write_text(path, text):
    """tmp に書いてから置き換える（途中で落ちても壊れたページを残さない）。LF 固定＝差分を汚さない。"""
    with open(path + '.tmp', 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    os.replace(path + '.tmp', path)


def _day_purge(lang):
    """DAY_KEEP_DAYS 以上前の日別ページを消す。判定はファイル名の日付と実時計(JST)。消した本数を返す。"""
    today = _now_jst().date()
    n = 0
    for dt in _day_files(lang):
        if (today - dt).days >= DAY_KEEP_DAYS:
            try:
                os.remove(os.path.join(_day_dir(lang), dt.isoformat() + '.html'))
                n += 1
            except OSError as e:
                print('NG 日別ページの削除(%s %s): %s' % (lang, dt, e))
    return n


def _fmt_day(dt, lang, short=False):
    if lang == 'en':
        return ('%s %d' % (_MON_EN[dt.month - 1], dt.day)) if short else '%s %d, %d' % (_MON_EN[dt.month - 1], dt.day, dt.year)
    if short:
        return '%d/%d(%s)' % (dt.month, dt.day, _WD_JA[dt.weekday()])
    return '%d年%d月%d日（%s）' % (dt.year, dt.month, dt.day, _WD_JA[dt.weekday()])


def _subst(tpl, vals):
    """__KEY__ を1回の走査で置き換える。題名の中に __X__ があっても二重に置換されない。"""
    return re.sub(r'__([A-Z]+)__', lambda m: vals.get(m.group(1), m.group(0)), tpl)


def _day_shelves(d, lang):
    """日別ページに載せる棚を (key, label, theme) の並びで返す。本体のタブ順に合わせる。殿堂入りは載せない。"""
    themes = {t['key']: t for t in d.get('themes', [])}
    if lang == 'en':
        order = [(k, l) for k, l, _q, _dur, _n in THEMES] + [('jptrend', 'Trending in Japan')]
        order = [(k, themes[k].get('label') or l) for k, l in order if k in themes]
    else:
        order = ([('trend', '総合')] if 'trend' in themes else []) + [(k, l) for (k, l, _q, _dur, _n) in THEMES if k in themes]
    own = [(OWN_KEY, OWN_LABEL)] if OWN_KEY in themes else []
    return [(k, l, themes[k]) for k, l in order + own if themes[k].get('videos')]


_day_ref = (None, None)       # _row_day が使う「公開からの時間」の基準（棚ごとに _day_page が差し替える）


def _row_day(v, i, lang):
    """日別ページの1行。1〜3位だけサムネイル（width/height 指定・lazy）。"""
    t0 = _clip(v['title'], 90)
    url = 'https://www.youtube.com/watch?v=' + html.escape(v['videoId'])
    a = _age(v, _day_ref[0], _day_ref[1])
    if lang == 'en':
        pub = ('published %d hour%s ago' % (a[1], '' if a[1] == 1 else 's')) if a and a[0] == 'h' else 'published ' + (v.get('publishedAt') or '')
        meta = '%s ｜ %s ｜ %s' % (v.get('channelTitle') or '', big_en(v.get('views') or 0), pub)
    else:
        pub = ('公開から%d時間' % a[1]) if a and a[0] == 'h' else '公開 ' + (v.get('publishedAt') or '')
        meta = '%s ｜ %s ｜ %s' % (v.get('channelTitle') or '', big(v.get('views') or 0), pub)
    th = ('<a class="th" href="' + url + '" target="_blank" rel="noopener"><img loading="lazy" width="320" height="180" src="' +
          html.escape(v.get('thumb') or '') + '" alt="' + html.escape(t0) + '"></a>') if i <= 3 else ''
    return ('<li class="' + ('top' if i <= 3 else 'rest') + '"><span class="n">' + str(i) + '</span>' + th +
            '<div class="tx"><a class="tt" href="' + url + '" target="_blank" rel="noopener">' + html.escape(t0) + '</a>'
            '<p class="mt">' + html.escape(meta) + '</p></div></li>')


def _row_day_small(v, i, lang):
    """うっちーPの歌は末尾に小さく（サムネ無し・先頭のハッシュタグ群は表示だけ落とす）。"""
    t0 = _clip(strip_lead_tags(v['title']), 90)
    url = 'https://www.youtube.com/watch?v=' + html.escape(v['videoId'])
    meta = (big_en(v.get('views') or 0) if lang == 'en' else big(v.get('views') or 0))
    return ('<li class="rest"><span class="n">' + str(i) + '</span><div class="tx"><a class="tt" href="' + url +
            '" target="_blank" rel="noopener">' + html.escape(t0) + '</a><p class="mt">' + html.escape(meta) + '</p></div></li>')


def _nav_parts(prv, nxt, lang):
    """前の日/次の日/一覧。前後はファイルが実在する日だけ。<!--PREV--><!--NEXT--> は隣の日のページから書き換える目印。"""
    if lang == 'en':
        p = ('<a href="%s.html">← Previous day (%s)</a>' % (prv.isoformat(), _fmt_day(prv, 'en', True))) if prv else ''
        n = ('<a href="%s.html">Next day (%s) →</a>' % (nxt.isoformat(), _fmt_day(nxt, 'en', True))) if nxt else ''
        idx = '<a href="index.html">All dates</a>'
    else:
        p = ('<a href="%s.html">← 前の日（%s）</a>' % (prv.isoformat(), _fmt_day(prv, 'ja', True))) if prv else ''
        n = ('<a href="%s.html">次の日（%s） →</a>' % (nxt.isoformat(), _fmt_day(nxt, 'ja', True))) if nxt else ''
        idx = '<a href="index.html">日付の一覧</a>'
    return ('<nav class="pn"><span><!--PREV-->' + p + '<!--/PREV--></span>' + idx +
            '<span><!--NEXT-->' + n + '<!--/NEXT--></span></nav>')


def _nav_html(dates, dt, lang):
    prv = max([x for x in dates if x < dt], default=None)
    nxt = min([x for x in dates if x > dt], default=None)
    return _nav_parts(prv, nxt, lang)


def _patch_nav(path, prv, nxt, lang):
    """隣の日のページの前後リンクだけを書き換える（目印が無い古い形のページは何もしない）。"""
    try:
        s = open(path, encoding='utf-8').read()
        if '<!--PREV-->' not in s or '<!--NEXT-->' not in s:
            return
        new = _nav_parts(prv, nxt, lang)
        pvh = re.search(r'<!--PREV-->(.*?)<!--/PREV-->', new, re.S).group(1)
        nxh = re.search(r'<!--NEXT-->(.*?)<!--/NEXT-->', new, re.S).group(1)
        s2 = re.sub(r'<!--PREV-->.*?<!--/PREV-->', lambda m: '<!--PREV-->' + pvh + '<!--/PREV-->', s, flags=re.S)
        s2 = re.sub(r'<!--NEXT-->.*?<!--/NEXT-->', lambda m: '<!--NEXT-->' + nxh + '<!--/NEXT-->', s2, flags=re.S)
        if s2 != s:
            _write_text(path, s2)
    except Exception as e:
        print('NG 日別ページの前後リンク更新 %s: %s' % (path, repr(e)[:100]))


def _alt_links(rel, lang):
    """hreflang。相手側の同じファイルが実在する時だけ張る（無いものに張ると404を指す）。rel は 日付.html か index.html。"""
    other = 'ja' if lang == 'en' else 'en'
    ex = os.path.exists(os.path.join(_day_dir(other), rel))
    ja_u, en_u = SITE_ROOT + 'd/' + rel, SITE_ROOT + 'en/d/' + rel
    s = '<link rel="alternate" hreflang="%s" href="%s">' % (lang, en_u if lang == 'en' else ja_u)
    if ex:
        s += '\n<link rel="alternate" hreflang="%s" href="%s">' % (other, en_u if other == 'en' else ja_u)
        s += '\n<link rel="alternate" hreflang="x-default" href="%s">' % ja_u
    return s


def _fit_desc(build, tails, hi=160):
    """説明文を hi 字以下に収める。まず定型の締め文を長いまま・題名を縮めながら試し、
    それでも入らなければ締め文を短くする（文の途中で切らない）。"""
    s = ''
    for tail in tails:
        for lim in (40, 30, 24, 18, 12, 8):
            s = build(lim, tail)
            if len(s) <= hi:
                return s
    return s[:hi - 1] + '…'


def _refresh_alt(lang, rel):
    """相手側の同じ日のページができた時、すでにあるこちら側のページの hreflang を張り直す（JP→EN の順に作るため、
    先に出来た側は相手の存在を知らない。hreflang は相互に張られていないと検索エンジンに無視される）。"""
    try:
        p = os.path.join(_day_dir(lang), rel)
        if not os.path.exists(p):
            return
        s = open(p, encoding='utf-8').read()
        s2 = re.sub(r'(?:<link rel="alternate" hreflang="[^"]*" href="[^"]*">\n?)+',
                    lambda m: _alt_links(rel, lang) + '\n', s, count=1)
        if s2 != s:
            _write_text(p, s2)
    except Exception as e:
        print('NG hreflang の張り直し(%s %s): %s' % (lang, rel, repr(e)[:100]))


def _day_page(d, lang, dt, dates):
    """その日の日別ページ(HTML文字列)と description を返す。"""
    global _day_ref
    shelves = _day_shelves(d, lang)
    if not shelves:
        raise ValueError('棚が無い')
    tkey, nkey = ('jptrend', 'jpnews') if lang == 'en' else ('trend', 'news')
    by = {k: t for k, _l, t in shelves}
    tt = by[tkey]['videos'][0] if tkey in by else None
    nt = by[nkey]['videos'][0] if nkey in by else None
    first = shelves[0][2]['videos'][0]
    genres = [s for s in shelves if s[0] not in (OWN_KEY, tkey)]
    known = [t for _k, _l, t in shelves if t.get('new_count') is not None and _k != OWN_KEY]
    newtot = sum(t['new_count'] for t in known) if known else None
    dl = _fmt_day(dt, lang)
    if lang == 'en':
        title = 'Japan’s YouTube video rankings for %s | Anime, News, J-Music & more - Japan Buzz' % dl

        def mk(lim, tail):
            s = 'Japan Buzz ranking for %s.' % dl
            if tt:
                s += ' Trending in Japan No. 1: “%s”.' % _clip(tt['title'], lim)
            if nt:
                s += ' Top Japan News video: “%s”.' % _clip(nt['title'], lim)
            return s + tail
        desc = _fit_desc(mk, (' Plus anime, J-Music, travel, food and cute clips, with views and publish times.',
                              ' Plus anime, J-Music, travel and food.', ''))
        h1 = 'Japan’s YouTube video rankings for %s' % dl
        intro = []
        if tt:
            intro.append('Trending in Japan No. 1 is “%s” (%s, %s).' % (_clip(tt['title']), tt.get('channelTitle') or '', big_en(tt.get('views') or 0)))
        if nt:
            intro.append('The top Japan News video is “%s” (%s).' % (_clip(nt['title']), nt.get('channelTitle') or ''))
        if newtot is not None:
            intro.append('New across every genre today: %d.' % newtot)
        intro = ' '.join(intro) or 'Rankings for the day, built from that day’s YouTube data.'
        back = '<a class="back" href="../">← Today’s rankings (Japan Buzz)</a>'
        sitename = 'Japan<span>Buzz</span>'
    else:
        title = '%sのYouTube動画ランキング｜ニュース・エンタメ・音楽ほか%dジャンル - 123Tube' % (dl, len(genres))

        def mk(lim, tail):
            s = '%sのYouTube動画ランキング。' % dl
            if tt:
                s += '総合1位は「%s」、' % _clip(tt['title'], lim)
            if nt:
                s += 'ニュース1位は「%s」。' % _clip(nt['title'], lim)
            return s + tail
        desc = _fit_desc(mk, ('エンタメ・音楽・ゲーム・アニメ・お金・恋愛など、ジャンルごとのベスト20を再生数と公開時間つきでまとめました。',
                              'ジャンルごとのベスト20を再生数つきでまとめました。', ''))
        h1 = '%sのYouTube動画ランキング' % dl
        intro = []
        if tt:
            intro.append('この日の総合1位は「%s」（%s・%s）。' % (_clip(tt['title']), tt.get('channelTitle') or '', big(tt.get('views') or 0)))
        if nt:
            intro.append('ニュースの1位は「%s」（%s）でした。' % (_clip(nt['title']), nt.get('channelTitle') or ''))
        if newtot is not None:
            intro.append('全ジャンルの新顔は合計%d本です。' % newtot)
        intro = ''.join(intro) or 'この日の台帳から作ったランキングの記録です。'
        back = '<a class="back" href="../">← きょうのランキング（本体）</a>'
        sitename = '123<span>Tube</span>'
    jump, secs = [], []
    for k, label, t in shelves:
        _day_ref = (_jst_to_utc(t.get('asof')), _date_of(t.get('asof')))
        own = (k == OWN_KEY)
        vids = t['videos']
        N = len(vids)
        if lang == 'en':
            h2 = label if own else ('%s: Top 3 and #4–#%d' % (label, N) if N > 3 else '%s: Top %d' % (label, N))
        else:
            h2 = label if own else ('%s ベスト3と4位〜%d位' % (label, N) if N > 3 else '%s ベスト%d' % (label, N))
        hl = '' if own else _hl_html(t, lang)
        lis = ''.join((_row_day_small(v, i, lang) if own else _row_day(v, i, lang)) for i, v in enumerate(vids, 1))
        jump.append('<li><a href="#s-%s">%s</a></li>' % (k, html.escape(label)))
        secs.append('<section id="s-%s"%s><h2>%s</h2>%s<ol class="rk">%s</ol></section>' % (
            k, ' class="small own"' if own else '', html.escape(h2), hl, lis))
    nav = _nav_html(dates, dt, lang)
    body = ('<header>' + back + '<p class="logo" style="margin-top:12px">' + sitename + '</p></header><main><article>'
            '<h1>' + html.escape(h1) + '</h1><p class="intro">' + html.escape(intro) + '</p>'
            '<ul class="jump">' + ''.join(jump) + '</ul>' + nav + ''.join(secs) + nav + '</article></main>')
    src = by.get(tkey) or shelves[0][2]
    items = [{'@type': 'ListItem', 'position': i, 'name': _clip(v['title'], 100),
              'url': 'https://www.youtube.com/watch?v=' + v['videoId']} for i, v in enumerate(src['videos'][:10], 1)]
    jsonld = ('<script type="application/ld+json">' +
              json.dumps({'@context': 'https://schema.org', '@type': 'ItemList', 'name': h1, 'numberOfItems': len(items),
                          'itemListElement': items}, ensure_ascii=False).replace('</', '<\\/') + '</script>')
    # 一覧(d/index.html)がこのページから読む記録。過去の data.json は残っていない（規約の30日）ので、ここが唯一の置き場
    metas = ('<meta name="x-day-top" content="' + html.escape(_clip((tt or first)['title'], 80), quote=True) + '">\n'
             '<meta name="x-day-news" content="' + html.escape(_clip(nt['title'], 80) if nt else '', quote=True) + '">')
    name = dt.isoformat() + '.html'
    me = SITE_ROOT + ('en/d/' if lang == 'en' else 'd/') + name
    tpl = open(os.path.join(HERE, 'template_day_en.html' if lang == 'en' else 'template_day.html'), encoding='utf-8').read()
    page = _subst(tpl, {'LANG': lang if lang == 'en' else 'ja', 'TITLE': html.escape(title), 'DESC': html.escape(desc, quote=True),
                        'CANON': me, 'ALT': _alt_links(name, lang), 'OGIMG': SITE_ROOT + ('en/og.png' if lang == 'en' else 'og.png'),
                        'METAS': metas, 'JSONLD': jsonld, 'BODY': body, 'UPD': html.escape(d.get('updated', ''))})
    return page, desc


def _read_day_meta(lang, dt):
    try:
        s = open(os.path.join(_day_dir(lang), dt.isoformat() + '.html'), encoding='utf-8').read()

        def g(n):
            m = re.search(r'<meta name="' + n + r'" content="([^"]*)">', s)
            return html.unescape(m.group(1)) if m else ''
        return g('x-day-top'), g('x-day-news')
    except Exception:
        return '', ''


def _day_index(lang, d):
    """日付の一覧(d/index.html)。置いてある日別ページを新しい順に（各ページの x-day-* メタを読む）。"""
    dates = _day_files(lang)
    if not dates:
        return
    rows = []
    for dt in reversed(dates):
        top, news = _read_day_meta(lang, dt)
        p = []
        if lang == 'en':
            if top:
                p.append('<p>Trending in Japan No. 1: ' + html.escape(top) + '</p>')
            if news:
                p.append('<p>Japan News No. 1: ' + html.escape(news) + '</p>')
        else:
            if top:
                p.append('<p>総合1位: ' + html.escape(top) + '</p>')
            if news:
                p.append('<p>ニュース1位: ' + html.escape(news) + '</p>')
        rows.append('<li><a class="dd" href="%s.html">%s</a>%s</li>' % (dt.isoformat(), _fmt_day(dt, lang), ''.join(p)))
    if lang == 'en':
        title, h1 = 'All dates — daily YouTube video rankings for Japan - Japan Buzz', 'Daily rankings: all dates'
        desc = 'One page per day, kept for the last %d days: each day’s Trending in Japan and Japan News No. 1 and the full top lists for anime, J-Music, travel, food and more.' % DAY_KEEP_DAYS
        back, site = '<a class="back" href="../">← Today’s rankings (Japan Buzz)</a>', 'Japan<span>Buzz</span>'
        lead = 'Every day gets its own page, kept for the last %d days.' % DAY_KEEP_DAYS
    else:
        title, h1 = '日付の一覧｜毎日のYouTube動画ランキング - 123Tube', '毎日のランキング 日付の一覧'
        desc = '毎日1枚ずつ残している日別ページの一覧です（直近%d日分）。その日の総合1位とニュース1位、ジャンルごとのベスト20を日付から探せます。' % DAY_KEEP_DAYS
        back, site = '<a class="back" href="../">← きょうのランキング（本体）</a>', '123<span>Tube</span>'
        lead = '1日に1枚、その日のランキングを残しています（直近%d日分）。' % DAY_KEEP_DAYS
    me = SITE_ROOT + ('en/d/' if lang == 'en' else 'd/') + 'index.html'
    body = ('<header>' + back + '<p class="logo" style="margin-top:12px">' + site + '</p></header><main><article>'
            '<h1>' + html.escape(h1) + '</h1><p class="intro">' + html.escape(lead) + '</p><ul class="dl">' + ''.join(rows) + '</ul></article></main>')
    tpl = open(os.path.join(HERE, 'template_day_en.html' if lang == 'en' else 'template_day.html'), encoding='utf-8').read()
    page = _subst(tpl, {'LANG': 'en' if lang == 'en' else 'ja', 'TITLE': html.escape(title), 'DESC': html.escape(desc, quote=True),
                        'CANON': me, 'ALT': _alt_links('index.html', lang), 'OGIMG': SITE_ROOT + ('en/og.png' if lang == 'en' else 'og.png'),
                        'METAS': '', 'JSONLD': '', 'BODY': body, 'UPD': html.escape(d.get('updated', ''))})
    _write_text(os.path.join(_day_dir(lang), 'index.html'), page)


def _past_block(lang):
    """本体ページのフッター上に出す「過去のランキング」（直近7日・ファイルがある日だけ）。無ければ空。"""
    dates = _day_files(lang)
    if not dates:
        return ''
    links = ' ／ '.join('<a href="d/%s.html">%s</a>' % (x.isoformat(), _fmt_day(x, lang, True)) for x in list(reversed(dates))[:7])
    if lang == 'en':
        return '<section class="past"><h2>Past rankings</h2><p>' + links + ' ／ <a href="d/index.html">All dates →</a></p></section>'
    return '<section class="past"><h2>過去のランキング</h2><p>' + links + ' ／ <a href="d/index.html">日付の一覧 →</a></p></section>'


def write_root_sitemap():
    """ルートの sitemap.xml に本体(JP)・en/・日別ページ・一覧を全部載せる（置いてあるファイルから作る）。"""
    today = _now_jst().strftime('%Y-%m-%d')
    urls = [(SITE_ROOT, today, 'daily', '1.0'), (SITE_ROOT + 'en/', today, 'daily', '1.0')]
    for lang, pre in (('ja', 'd/'), ('en', 'en/d/')):
        dts = _day_files('en' if lang == 'en' else 'ja')
        if not dts:
            continue
        urls.append((SITE_ROOT + pre + 'index.html', today, 'daily', '0.6'))
        for dt in reversed(dts):
            urls.append((SITE_ROOT + pre + dt.isoformat() + '.html', dt.isoformat(), 'never', '0.5'))
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' +
           ''.join('  <url>\n    <loc>%s</loc>\n    <lastmod>%s</lastmod>\n    <changefreq>%s</changefreq>\n    <priority>%s</priority>\n  </url>\n' % u
                   for u in urls) + '</urlset>\n')
    _write_text(os.path.join(HERE, 'sitemap.xml'), xml)
    return len(urls)


def _day_pass(d, lang):
    """日別ページ一式を作り直し、本体に出す「過去のランキング」のHTMLを返す。**絶対に例外を外へ出さない**
    （日別ページが壊れても、本体の index.html の更新は止めない）。API は呼ばない。"""
    past = ''
    try:
        dt = _date_of(d.get('updated'))
        if dt is None:
            raise ValueError('updated が読めない: %r' % d.get('updated'))
        os.makedirs(_day_dir(lang), exist_ok=True)
        removed = _day_purge(lang)
        dates = sorted(set(_day_files(lang)) | {dt})
        page, desc = _day_page(d, lang, dt, dates)
        _write_text(os.path.join(_day_dir(lang), dt.isoformat() + '.html'), page)
        i = dates.index(dt)
        if i > 0:
            _patch_nav(os.path.join(_day_dir(lang), dates[i - 1].isoformat() + '.html'), dates[i - 2] if i > 1 else None, dt, lang)
        if i + 1 < len(dates):
            _patch_nav(os.path.join(_day_dir(lang), dates[i + 1].isoformat() + '.html'), dt, dates[i + 2] if i + 2 < len(dates) else None, lang)
        _day_index(lang, d)
        _refresh_alt('ja' if lang == 'en' else 'en', dt.isoformat() + '.html')     # 相手側にも今できた hreflang を張る（相互でないと無効）
        _refresh_alt('ja' if lang == 'en' else 'en', 'index.html')
        n = write_root_sitemap()
        print('DAY-PAGES(%s) %s bytes=%d desc=%d字 置いてある日=%d 削除=%d sitemap=%dURL' % (
            lang, dt.isoformat(), len(page.encode('utf-8')), len(desc), len(dates), removed, n))
    except Exception as e:
        print('NG 日別ページ(%s): %s（本体の更新は続ける）' % (lang, repr(e)[:200]))
    try:
        past = _past_block(lang)
    except Exception as e:
        print('NG 過去のランキング(%s): %s' % (lang, repr(e)[:120]))
    return past


# ---------------------------------------------------------------- main

def main():
    global _fallback_used
    _fallback_used = 0
    if not API_KEY:
        print('FATAL: 環境変数 YT_API_KEY が未設定'); sys.exit(1)
    hist = read_json(HIST, {})
    # 前日の結果。取得に失敗したテーマだけ、これを引き継いで穴を空けないために使う。
    _pd = read_json(DATA, {})
    prev_themes = dict((t['key'], t) for t in _pd.get('themes', []) if t.get('key'))
    prev_updated = _pd.get('updated', '')
    now_jst = _now_jst().strftime('%Y-%m-%d %H:%M')
    # 🚨 2026-11-28: 「前回から6時間以内なら何もしない」(MIN_INTERVAL_H)をやめて、日付と時刻で決める計画へ（plan_run の注記参照）。
    #    daily.yml は30分おきに発火する。FORCE=1（手動実行）は必ずフルビルド。
    _plan = plan_run(_now_jst().replace(tzinfo=None), prev_updated, _pd.get('news_updated', ''),
                     bool(os.environ.get('FORCE')))
    if _plan == 'skip':
        print('SKIP 今回は何もしない（前回のフルビルド %s・ニュース更新 %s・今は %s JST）'
              % (prev_updated, _pd.get('news_updated') or '—', now_jst))
        return
    if _plan == 'news':
        print('PLAN ニュースだけ更新（今日のフルビルドは済み・前回のニュース更新 %s）' % (_pd.get('news_updated') or prev_updated))
        news_only()
        return
    print('PLAN フルビルド（前回 %s）' % (prev_updated or 'なし'))
    data = {'region': REGION, 'site': SITE_URL,
            # GitHub Actions は UTC で動くので、表示は日本時間に直す
            'updated': now_jst,
            # 🆕 ニュース棚の最終更新。フルビルドの時も同じ値（ニュースだけ更新は news_updated だけ進む）
            'news_updated': now_jst,
            'themes': []}
    newhist, failed, carried, pending = {}, [], [], []
    # 🚨 連日居座りの記録（2026-09-02）。前回ベスト3だった動画の連続日数を引き継ぐ。
    #    streak を持たない古い台帳は「1日目」とみなす。
    #    大きく出るカードは各タブ3枚だけ。同じ動画が複数タブのベスト3に並ぶと「まとめ」に
    #    見えないので、先に他タブへ出した動画(_used_ids)も rank_today の block に渡す。
    prev_streak = {}
    for _k, _t in prev_themes.items():
        for _v in (_t.get('videos') or [])[:3]:
            prev_streak[(_k, _v['videoId'])] = int(_v.get('streak') or 1)
    # 連続「日数」であって連続「ビルド回数」ではない。同じ日に2回走っても+1しない
    # （2026-09-02 夜に2回ビルドしたら1日で streak=2 になり、翌朝に全部入れ替わりかけた）。
    same_day = bool(prev_updated) and prev_updated[:10] == now_jst[:10]
    streak_step = 0 if same_day else 1
    # 🆕 2026-10-09 棚に出た通算日数（棚キー → {動画ID: 日数}）。上限に達した動画を4位以下の後ろへ回すのに使う。
    #    shelf_days を持たない古い台帳は空＝全動画0日から数え始める。
    prev_shelf = dict((_k, dict(_t.get('shelf_days') or {})) for _k, _t in prev_themes.items())
    # 殿堂入りキャッシュ。上の段から歴代組を外すために**取り直す前**の中身を使う。
    # （歴代はほぼ動かないので1日古くても実害が無く、循環参照を避けられる）
    hofc = load_hof()
    hof_ids = dict((k, set(v['videoId'] for v in (e.get('videos') or [])))
                   for k, e in hofc.items())
    jobs = [('trend', '総合', None, None, '今日いちばん伸びている動画。毎日入れ替わります。')] + \
           list(THEMES) + [(OWN_KEY, OWN_LABEL, None, None, OWN_NOTE)]
    for key, label, q, dur, note in jobs:
        pool, how, alive = [], '', set()
        try:
            # 🆕 2026-11-28 sources.json に発信元がある棚（ニュース・エンタメ）は、チャンネルの新着から作る。
            #    取れなかった日は chan が None のまま＝下の従来の取得経路（カテゴリ急上昇＋検索）へ落ちる（棚を空にしない）。
            chan = None
            if key not in ('trend', OWN_KEY) and source_cfg(key):
                _hot = key in HOT_KEYS
                # ニュース棚だけは「他のタブに先に出た動画」を1〜3位から外さない（2026-11-28 PM検証）。
                # その日いちばん大きいニュースは総合（急上昇）にも載る。外すと、最大の話題が4位以下に落ちて
                # 「今日のニュース」の1位が二番手の話題になる（実測: 問責決議案の140万回の動画が4・5位だった）。
                _blk = set(vid for (k2, vid), s in prev_streak.items()
                           if k2 == key and s >= TOP3_MAX_STREAK) | (set() if key in NEWS_KEYS else set(_used_ids))
                _tir = set(vid for vid, n in prev_shelf.get(key, {}).items()
                           if n >= (HOT_SHELF_MAX_DAYS if _hot else SHELF_MAX_DAYS))
                try:
                    chan = channel_shelf_route(key, skip_top=_blk | _tir)
                except Exception as e:
                    print('   └ %s: チャンネルの新着は作れず（%s）。従来の取得経路へ' % (label, str(e)[:100]))
            if key == 'trend':
                # 公式の急上昇チャートそのもの＝すでに「その日いちばん伸びているもの」の並び。
                # ここだけは自前で並べ替えない（YouTube側の順位が最も正確なため）。
                pool = trending()
                vids = pool[:LIST_N]
            elif key == OWN_KEY:
                pool = own_songs()
                vids = pool
            elif chan is not None:
                vids, pool, how = chan
                alive = set(v['videoId'] for v in pool)
                vids = demote_used(vids, keep_head=3)    # ベスト3は確定済み。4位以下だけ既出を後ろへ
                for v in vids:
                    _used_ids.add(v['videoId'])
            else:
                hot = key in HOT_KEYS                     # 旬タブ=情報の鮮度が命
                tiers = HOT_TIERS if hot else NORMAL_TIERS
                fill_max = HOT_FILL_DAYS if hot else FILL_DAYS
                cat = CATEGORY.get(key)
                hofset = hof_ids.get(key, set())
                # ベスト3から外すもの: 連日居座り(streak上限) と 先に他タブへ出した動画。
                # どちらも4位以下には残す（消さない）。
                block = set(vid for (k2, vid), s in prev_streak.items()
                            if k2 == key and s >= TOP3_MAX_STREAK) | set(_used_ids)
                # 棚に出ずっぱりの動画（通算の上限に達したもの）。4位以下の後ろへ回す。
                tired = set(vid for vid, n in prev_shelf.get(key, {}).items()
                            if n >= (HOT_SHELF_MAX_DAYS if hot else SHELF_MAX_DAYS))
                fill = []                                # 4位以下を埋めるための候補
                if cat:
                    # カテゴリがある棚は検索を使わず1ユニット。急上昇の並びをそのまま使う
                    globals()['_cat_key'] = key
                    pool = category_videos(cat, dur)
                    vids = rank_today(pool, hist, hofset, keep_order=True, tiers=tiers, block=block)
                    fresh3 = [v for v in vids[:3] if age_days(v) <= tiers[-1]]
                    # 急上昇の横長動画は日によって数本しか無い（実測: かわいい6本・エンタメ0本）。
                    # ベスト3は急上昇を優先し、足りない分と4位以下を検索で埋める。
                    # 検索が尽きていても**急上昇の分は必ず出る**ので、失敗しても続行する。
                    if (len(vids) < LIST_N or len(fresh3) < 3) and q:
                        try:
                            fill = theme_videos(q, dur, window=fill_max, key=key)
                        except Exception as e:
                            print('   └ 検索での補完は見送り（%s）' % str(e)[:60])
                    if len(fresh3) < 3 and fill:
                        # カテゴリだけではベスト3が埋まらない → 急上昇を先頭に、検索候補をおすすめ順で
                        # 後ろに繋いで選び直す（急上昇の並びは崩さない）
                        seen = set(v['videoId'] for v in pool)
                        # 出ずっぱりの動画は検索候補の後ろへ（急上昇の並びには手を付けない）
                        extra = sorted([v for v in fill if v['videoId'] not in seen],
                                       key=lambda x: (x['videoId'] in tired, -osusume_score(x)))
                        print('   └ 急上昇だけでは%d日以内が%d本。検索候補%d本を混ぜて選び直す'
                              % (tiers[-1], len(fresh3), len(extra)))
                        pool = pool + extra
                        vids = rank_today(pool, hist, hofset, keep_order=True, tiers=tiers, block=block)
                        globals()['_last_window'] = '今日の急上昇＋直近%d日の検索' % fill_max
                    else:
                        globals()['_last_window'] = '今日の急上昇（カテゴリ別）'
                else:
                    # カテゴリが無い棚は検索。**1つの窓で1回だけ**投げ（旬14日／通常31日）、
                    # ベスト3は新しい層から埋め、残りをそのまま4位以下に回す。
                    pool = theme_videos(q, dur, window=fill_max, key=key)
                    # ベスト3にも出ずっぱりの動画は選ばない（block は「足りない時だけ許す」扱い）
                    _lim = (_fresh_only.get(key, set()), FRESH_MAX[key]) if key in FRESH_MAX else None
                    vids = rank_today(pool, hist, hofset, tiers=tiers, block=block | tired, tired=tired,
                                      limit=_lim)
                    fill = pool
                if fill:
                    vids = topup(vids, fill, hofset, max_age=fill_max, tired=tired)
                alive = set(v['videoId'] for v in pool) | set(v['videoId'] for v in fill)
                # 4位以下に再生数が極端に少ない動画（数百回）を並べない。10本残るなら切る。
                # 「20本埋める」より「人が見たいと思うものだけ」が内田さんの基準（2026-08-27）。
                _ok = [v for v in vids if v.get('views', 0) >= FILL_MIN_VIEWS]
                if len(_ok) >= 10 and len(_ok) < len(vids):
                    print('   └ 再生%d回未満の%d本を外す（%d本→%d本）'
                          % (FILL_MIN_VIEWS, len(vids) - len(_ok), len(vids), len(_ok)))
                    vids = _ok
                vids = demote_used(vids, keep_head=3)    # ベスト3は確定済み。4位以下だけ既出を後ろへ
                for v in vids:
                    _used_ids.add(v['videoId'])
                # 読者向けの説明なので、記号の羅列でなく「何を・どう並べたか」が読める形にする
                how = '選び方: %s ／ 並び: %s ／ ベスト3は公開%d日以内から' % (_last_window, _last_mode, _last_top_age)
        except Exception as e:                      # 1テーマ失敗で全体を落とさない
            print('NG %s: %s' % (label, str(e)[:160]))
            vids = None
        if vids and key not in ('trend', OWN_KEY):
            # 連続日数を記録する。ベスト3に入った動画は前回の値+1、外れた動画は消す。
            for v in vids:
                v.pop('streak', None)
            for v in vids[:3]:
                _p = prev_streak.get((key, v['videoId']))
                v['streak'] = (_p + streak_step) if _p else 1
            _long = [v for v in vids[:3] if v['streak'] > TOP3_MAX_STREAK]
            if _long:
                print('   └ ⚠️ 代わりが無く%d日目のベスト3を許容: %s'
                      % (TOP3_MAX_STREAK + 1, ', '.join(v['title'][:20] for v in _long)))
        if not vids:
            # 🚨 前日分を引き継ぐ（2026-08-26 追加）。
            #    それまでは1テーマでも欠けると何も書かずに中断していたので、
            #    検索クォータが尽きた日は **サイトが丸ごと1日更新されなかった**。
            #    壊れたデータを書かないという原則は守りつつ、
            #    「昨日のまま」で穴を埋めれば13タブは揃う。古いことは画面とログに明記する。
            keep = prev_themes.get(key)
            if keep and keep.get('videos'):
                print('   └ %s は前日分を引き継ぎ（%d本・%s 時点）'
                      % (label, len(keep['videos']), keep.get('asof') or prev_updated or '前回'))
                carried.append(label)
                # 「今日すでに取れていた分」を引き継いだだけなら古くない。
                # 同じ日のうちに2回走った時に全タブへ「古いです」と出すのは事実に反する。
                _asof = keep.get('asof') or prev_updated or data['updated']
                theme = dict(keep, label=label, note=note, asof=_asof,
                             stale=older_than_a_day(_asof, data['updated']),
                             carried_days=int(keep.get('carried_days', 0)) + 1)
                data['themes'].append(theme)
                for v in theme['videos']:
                    newhist[v['videoId']] = v['views']
                continue
            # 新設したばかりのジャンルは前日分が無くて当たり前。
            # それを「失敗」に数えると、1つ足しただけでサイト全体が更新されなくなる。
            # 取れるようになるまで、そのタブは出さずに待てばいい。
            if key not in prev_themes:
                print('SKIP %s（新設・今回は取得できず。次回に持ち越し）' % label)
                pending.append(label)
            else:
                print('EMPTY %s（前日分も無いので穴になる）' % label)
                failed.append(label)
            continue
        # 🚨 履歴は候補プール全部を残す（表示した20本だけだと、翌日ランク外から
        #    上がってきた動画の「伸び」が計算できず、上の段が日替わりにならない）。
        for v in pool:
            newhist[v['videoId']] = v['views']
        for r, v in enumerate(vids, 1):
            v['rank'] = r
            if v.get('delta') is None:              # rank_today が入れていればそのまま使う
                prev = hist.get(v['videoId'])
                v['delta'] = (v['views'] - prev) if isinstance(prev, int) else None
            newhist[v['videoId']] = v['views']
        theme = {'key': key, 'label': label, 'note': note, 'videos': vids,
                 'asof': data['updated'], 'stale': False, 'how': how, 'carried_days': 0}
        # 🆕 2026-10-09 棚に出た通算日数を更新する。候補から消えた動画は忘れる（台帳を際限なく育てない）。
        #    同じ日の作り直しでは増やさない（streak と同じ理由）。今日はじめて出た動画は1日目。
        if key not in ('trend', OWN_KEY):
            _sp = prev_shelf.get(key, {})
            _on = set(v['videoId'] for v in vids)
            _sd = dict((vid, n) for vid, n in _sp.items() if vid in alive or vid in _on)
            for vid in _on:
                _sd[vid] = max(1, int(_sp.get(vid, 0)) + streak_step)
            theme['shelf_days'] = _sd
        # 🆕 今日の新顔（2026-09-02 内田さん承認）。昨日の棚に無かった動画に印を付け、本数を数える。
        #    比較相手は「最後に別の日に作った棚」。同じ日に2回走った時は前回が残した yesterday_ids を使う
        #    （それが無い＝今日最初の作り直しなら印を付けない。1時間前との差を「新顔」と呼ぶのは嘘になる）。
        if key != OWN_KEY:
            _pt = prev_themes.get(key) or {}
            if same_day:
                base = set(_pt['yesterday_ids']) if _pt.get('yesterday_ids') is not None else None
            else:
                base = set(v['videoId'] for v in (_pt.get('videos') or [])) or None
            for v in vids:
                v['new'] = bool(base) and v['videoId'] not in base
            if base is not None:
                theme['yesterday_ids'] = sorted(base)
                theme['new_count'] = sum(1 for v in vids if v.get('new'))
                # 入れ替わりが少ない日が何日続いているか（2026-10-09）。新顔が QUIET_NEW 本を超えた日に0へ戻す。
                # 同じ日の作り直しでは増やさない。監視が日数で読む（理由は QUIET_NEW の注記）。
                _quiet = int(_pt.get('quiet_days') or 0)
                if theme['new_count'] > QUIET_NEW:
                    _quiet = 0
                elif not same_day:
                    _quiet += 1
                theme['quiet_days'] = _quiet
        # 固定表示の1本があれば実データを取り直して添える（失敗しても本体は落とさない）
        if key in PINNED:
            try:
                got = hydrate([PINNED[key]['videoId']], drop_vertical=False)
                if got:
                    theme['pinned'] = dict(got[0], lead=PINNED[key]['lead'], note=PINNED[key]['note'])
                    print('   └ pinned: %s' % got[0]['title'][:40])
                else:
                    print('   └ NG pinned: 動画が取得できない（非公開/削除の疑い）')
            except Exception as e:
                print('   └ NG pinned: %s' % str(e)[:80])
        data['themes'].append(theme)
        print('OK %s (%d)' % (label, len(vids)))

    # 棚ごとの新顔の本数を必ず1行で出す（2026-10-09）。閾値内の日も省略しない＝少ない日が続いても
    # ログから消えない（CLAUDE.md 最上位ルール(-0.4)）。
    print('NEW 棚ごとの新顔: ' + ' / '.join(
        '%s %s/%d%s' % (t['label'], t.get('new_count', '—'), len(t['videos']),
                        ('(少ない日%d日目)' % t['quiet_days']) if t.get('quiet_days') else '')
        for t in data['themes'] if t['key'] != OWN_KEY))

    # 🚨 部分失敗で既存サイトを上書きしない（2026-08-26 事故: 8テーマ失敗したのに
    #    「3件以上あればOK」という緩いガードを通ってしまい、13タブが5タブに欠けた状態で
    #    index.html を上書きした）。**成功が全体の大半でなければ何も書かずに落とす**のが正解。
    expected = len(jobs) - len(pending)      # 新設で未取得のものは母数から外す
    if pending:
        # 握り潰さない（最上位ルール(-0.4)）。出せなかったタブは必ず名前を出す。
        print('PENDING %d ジャンルが新設・未取得（タブはまだ出ない）: %s' % (len(pending), pending))
    if carried:
        # 握り潰さない（最上位ルール(-0.4)）。閾値内でも必ず数を出す。
        print('CARRIED %d/%d テーマが前日分の引き継ぎ: %s' % (len(carried), expected, carried))
    # 何日連続で引き継いでいるかを必ず出す。日数を出さないと、同じ滞りが何日続いても
    # 「既知issue」として見えなくなる（CLAUDE.md 最上位ルール(-0.4)）。
    _stuck = [(t['label'], t.get('carried_days', 0)) for t in data['themes']
              if t.get('carried_days', 0) >= 1]
    if _stuck:
        print('STALL 引き継ぎ日数: %s' % ', '.join('%s=%d日' % x for x in sorted(_stuck, key=lambda y: -y[1])))
    _worst = max([d for _l, d in _stuck] or [0])
    if _worst >= 3:
        print('ESCALATE %d日以上更新できていないジャンルがある。検索語かクォータを見直すこと' % _worst)
    if len(carried) > expected // 2:
        print('WARN 半数以上が引き継ぎ。検索クォータか検索語の問題を疑うこと')
    # 🚨 以前は `if failed or ...` だったので、1ジャンルが空になっただけで
    #    17/18 取れていてもサイトが更新されなかった（緩和条件が死んでいた）。
    #    穴が1つなら、そのタブを出さずに残りを更新するほうが読者の利益になる。
    if failed:
        print('WARN %d ジャンルが空（そのタブは出さない）: %s' % (len(failed), failed))
    if len(data['themes']) < expected - 1:
        print('FATAL: %d/%d テーマしか取得できず（失敗=%s）。既存サイトを壊さないため何も書かずに中断'
              % (len(data['themes']), expected, failed or 'なし'))
        print('       原因の定番: search.list は "Search Queries per day" という'
              '総合10,000ユニットとは別枠の日次上限を持つ。1日に何度もフルビルドすると先にここが尽きる。')
        sys.exit(1)

    # 殿堂入りは毎日のタブが全部揃ってから、余った枠で少しずつ取り直す。
    # 補完(fallback)を使った日は検索の日次別枠が危ないのでスキップする＝毎日の更新を最優先。
    # 🚨 以前は「補完を1回でも使った日は殿堂入りを止める」だったが、_fallback_used は
    #    全ジャンル共有のカウンタなので、18分の1でも薄いジャンルがあれば毎日全停止し、
    #    殿堂入りが永久に更新されなくなる（＝APIデータ30日ルールにも抵触する）。
    #    実際に投げた検索回数で判断し、さらに極端に古いものは枠を無視して必ず1件救う。
    if _search_calls < SEARCH_SOFT_CAP:
        allow = HOF_PER_RUN
    elif any(hof_age(e) >= HOF_FORCE_AGE for e in hofc.values()):
        allow = 1                                   # 古すぎるものだけは何としても1件更新する
    else:
        allow = 0
    print('殿堂入り判定: search %d回 / 上限%d → 今回%d件' % (_search_calls, SEARCH_SOFT_CAP, allow))
    hofc, hof_done = refresh_hof(hofc, allow)
    save_hof(hofc)
    _ages = sorted(hof_age(e) for e in hofc.values())
    print('殿堂入り: %d/%dジャンル保有・最古%s日・今日更新=%s'
          % (len(hofc), len(THEMES), _ages[-1] if _ages else '—', hof_done or 'なし'))

    write_json(DATA, data)
    write_json(HIST, newhist)
    pool_save()                                     # 検索プールを残す＝同じ日の再実行で検索枠を使わない
    size = render(data, hofc)
    write_sitemap()
    print('DONE themes=%d videos=%d bytes=%d failed=%s carried=%s' % (
        len(data['themes']), sum(len(t['videos']) for t in data['themes']), size,
        failed or 'なし', carried or 'なし'))


def _mode_en(japanese_mode):
    """rank_today() が _last_mode に残す日本語の説明文を、EN版の「how」表示用に英訳する。
    rank_today() 自体は改変しない（JP版が使う日本語文言のまま）。2026-09-03
    実測で「how」欄に日本語がそのまま漏れていたので追加（UI文言は全部英語ルール）。"""
    m = japanese_mode or ''
    if m.startswith('前日からの伸び順'):
        return '1-day growth'
    if m.startswith('再生回数順'):
        return 'total views (not enough growth history yet)'
    if m.startswith('急上昇順'):
        return "YouTube's own trending order"
    return 'views'


def jmusic_videos():
    """J-Music 棚。日本の音楽カテゴリ(10)の急上昇を YouTube の並びのまま返す（1ユニット・検索0回）。
    縦動画は hydrate が外す。70秒以下も外す。題名は日本語のまま出す方針（Trending in Japan と同じ）。"""
    r = api('videos', {'part': 'id', 'chart': 'mostPopular', 'regionCode': 'JP', 'videoCategoryId': '10',
                       'maxResults': 50})
    ids = [i['id'] for i in r.get('items', [])]
    order = dict((i, n) for n, i in enumerate(ids))
    got = [v for v in hydrate(ids) if v.get('_secs', 0) > SHORTS_MAX_SEC and '#short' not in v['title'].lower()]
    got.sort(key=lambda v: order.get(v['videoId'], 999))     # videos.list は id 順で返るとは限らない＝急上昇の順へ戻す
    return dedupe_titles(got)


def is_english_title(t):
    """曲名が英語か。「曲名」は題名の中の最初の「」『』の中身で判定する（無ければ先頭のハッシュタグ群を除いた題名全体）。
    ASCII の英字が文字（かな・漢字・英字…）の8割以上なら英語。
    「#歌#作詞作曲「A Sea of Milk」Lyrics: Ucchi」のように日本語の飾りが付く題名も拾い、
    「fabas -song : kiku「夜の手」作詞…」のように英語の飾りが付いた日本語の曲名は拾わない
    （2026-11-28 実測: 英語の曲名は20本中5本。題名全体の比率だと per person は5割・夜の手も5割で見分けがつかなかった）。"""
    t = strip_lead_tags(t)
    m = re.search(r'[「『]([^」』]+)[」』]', t)
    core = m.group(1) if m else t
    letters = [c for c in core if c.isalpha()]
    ascii_n = sum(1 for c in letters if c.isascii())
    return ascii_n >= 6 and ascii_n >= len(letters) * 0.8


def english_first(vids):
    """英語版の Ucchii-P's Songs: 英語の題名の曲を先頭へ（元の再生数順は保つ）。読めない題名が20本並ぶのを避ける。"""
    en = [v for v in vids if is_english_title(v['title'])]
    return en + [v for v in vids if v not in en]


def main_en():
    """Japan Buzz（英語版）のビルド。configure_edition('en') 済みが前提。

    JP版 main() と同じ低レベル部品（theme_videos/rank_today/topup/hydrate/trending/own_songs/
    cap_channel/dedupe_titles/demote_used/streak連続居座り防止/pool.json再利用/縦動画除外/
    部分失敗ガード）をそのまま再利用しつつ、ジョブ構成だけ6タブ・殿堂入り無しに変える。
    2026-10-09: 新着の追い検索(FRESH_EN)・棚に出た通算日数(shelf_days)・入れ替わりの少ない日数(quiet_days)も
    JP版と同じ部品で入れた（それまで英語版は4位以下に鮮度の決まりが無く、新顔は1日2〜3本だった）。
    JP版 main() 自体は一切変更しない（このファイル内の別関数）。
    """
    if not API_KEY:
        print('FATAL: 環境変数 YT_API_KEY が未設定'); sys.exit(1)
    hist = read_json(HIST, {})
    _pd = read_json(DATA, {})
    prev_themes = dict((t['key'], t) for t in _pd.get('themes', []) if t.get('key'))
    prev_updated = _pd.get('updated', '')
    now_jst = _now_jst().strftime('%Y-%m-%d %H:%M')
    # 🚨 2026-11-28 JP版と同じ計画（plan_run）。日付と時刻でフル/ニュースだけ/何もしない を決める。
    #    EN版は自分の data.json(en/data.json)の更新時刻で決める（JP版の成否に引きずられない）。
    _plan = plan_run(_now_jst().replace(tzinfo=None), prev_updated, _pd.get('news_updated', ''),
                     bool(os.environ.get('FORCE')))
    if _plan == 'skip':
        print('SKIP(en) nothing to do (last full build %s, news %s, now %s JST)'
              % (prev_updated, _pd.get('news_updated') or '-', now_jst))
        return
    if _plan == 'news':
        print('PLAN(en) news-only refresh (last news update %s)' % (_pd.get('news_updated') or prev_updated))
        news_only()
        return
    print('PLAN(en) full build (previous %s)' % (prev_updated or 'none'))
    data = {'region': REGION, 'site': SITE_URL, 'updated': now_jst, 'news_updated': now_jst, 'themes': []}
    newhist, failed, carried, pending = {}, [], [], []
    prev_streak = {}
    for _k, _t in prev_themes.items():
        for _v in (_t.get('videos') or [])[:3]:
            prev_streak[(_k, _v['videoId'])] = int(_v.get('streak') or 1)
    same_day = bool(prev_updated) and prev_updated[:10] == now_jst[:10]
    streak_step = 0 if same_day else 1
    # 🆕 2026-10-09 棚に出た通算日数（棚キー → {動画ID: 日数}）。JP版 main() と同じ仕組みで、上限
    #    (SHELF_MAX_DAYS・英語版に旬タブは無いので全タブ同じ)に達した動画を4位以下の後ろへ回す。
    #    shelf_days を持たない古い台帳は空＝全動画0日から数え始める。
    prev_shelf = dict((_k, dict(_t.get('shelf_days') or {})) for _k, _t in prev_themes.items())

    # 'jptrend' = 「Trending in Japan」。JP版の総合と同じ情報源(mostPopular region=JP)を
    # region引数だけ変えて直接取る＝検索を使わず1u。翻訳しない方針なのでタイトルはそのまま。
    jobs = [('jptrend', 'Trending in Japan', None, None,
             "Japan's own overall trending chart, straight from YouTube. Titles stay in Japanese on "
             "purpose — the thumbnail tells the story even if you can't read the words.")] + \
           list(THEMES) + [(OWN_KEY, OWN_LABEL, None, None, OWN_NOTE)]

    for key, label, q, dur, note in jobs:
        pool, how, alive = [], '', set()
        try:
            if key == 'jptrend':
                pool = trending(region='JP')
                vids = pool[:LIST_N]
            elif key == OWN_KEY:
                pool = own_songs()          # チャンネルは共通。ownch_top.jsonキャッシュもJP版と共有
                vids = english_first(pool)  # 🆕 英語の題名の曲を先頭へ（表示は並びだけ・台帳の title は変えない）
            elif key == 'jpnews':
                # 🆕 2026-11-28 日本のニュース（英語）。en/sources.json のニュース局の新着から作る（検索0回）。
                #    取れない日は例外 → 前日引き継ぎ（従来の取得経路は無い新設の棚）
                _blk = set(vid for (k2, vid), st in prev_streak.items() if k2 == key and st >= TOP3_MAX_STREAK)
                vids, pool, how = channel_shelf_route(key, skip_top=_blk)
                alive = set(v['videoId'] for v in pool)
            elif key == 'jmusic':
                # 🆕 2026-11-29 en/sources.json に jmusic があれば、日本の音楽の急上昇＋レーベル・THE FIRST TAKE の新着を
                #    「公開からの時間あたりの再生数」で並べる（検索0回）。YouTube の急上昇の並びのままだと、同じ曲が
                #    1〜2週間居すわる（11/29 朝: 20本中新顔2本・公開372時間前の曲が20位）。
                #    作れなかった日・設定が無い日は、従来の「急上昇の並びのまま」へ戻す（棚を空にしない）。
                chan = None
                if source_cfg(key):
                    _blk = set(vid for (k2, vid), st in prev_streak.items() if k2 == key and st >= TOP3_MAX_STREAK)
                    _tir = set(vid for vid, n in prev_shelf.get(key, {}).items() if n >= SHELF_MAX_DAYS)
                    try:
                        chan = channel_shelf_route(key, skip_top=_blk | _tir)
                    except Exception as e:
                        print('   └ jmusic: channel route failed (%s) -> trending order' % str(e)[:100])
                if chan is not None:
                    vids, pool, how = chan
                    alive = set(v['videoId'] for v in pool)
                else:
                    # 従来: 日本の音楽カテゴリの急上昇を、YouTube の並びのまま（1ユニット・検索0回）。題名は日本語のまま出す
                    pool = jmusic_videos()
                    vids = pool[:LIST_N]
                    how = "source: YouTube's music trending chart for Japan / order: YouTube's own trending order"
            else:
                # EN版は全タブ NORMAL_TIERS(7/14/30日)・FILL_DAYS(31日)固定。旬/通常の区別は無い。
                block = set(vid for (k2, vid), s in prev_streak.items()
                            if k2 == key and s >= TOP3_MAX_STREAK) | set(_used_ids)
                # 棚に出ずっぱりの動画（通算の上限に達したもの）。ベスト3には選ばず、4位以下の後ろへ回す
                # （消さない。代わりが足りない日は残る）。
                tired = set(vid for vid, n in prev_shelf.get(key, {}).items() if n >= SHELF_MAX_DAYS)
                pool = theme_videos(q, dur, window=FILL_DAYS, key=key)
                _before = len(pool)
                pool = [v for v in pool if on_topic_en(key, v)]
                if _before - len(pool):
                    print('   └ drop %d off-topic (topic rules for this shelf): %d -> %d'
                          % (_before - len(pool), _before, len(pool)))
                _minv = EN_SEARCH_MIN_VIEWS.get(key, 0)
                if _minv:
                    _b2 = len(pool)
                    pool = [v for v in pool if v.get('views', 0) >= _minv]
                    print('   └ drop %d under %d views for this shelf: %d -> %d' % (_b2 - len(pool), _minv, _b2, len(pool)))
                # 🆕 2026-11-29 公開から EN_MAX_AGE_H 時間より古い動画は並べない（Travel / Food・理由は定数の注記）。
                #    時刻(pubTs)が読めない動画は古い側に倒す（新しい扱いにすると古い動画が紛れ込むのを止められない）。
                _maxh = EN_MAX_AGE_H.get(key)
                if _maxh:
                    _b3 = len(pool)
                    pool = [v for v in pool if (hours_since(v) if hours_since(v) is not None else 10 ** 6) <= _maxh]
                    print('   └ keep only the last %dh for this shelf: %d -> %d' % (_maxh, _b3, len(pool)))
                _tiers = EN_TIERS.get(key, NORMAL_TIERS)
                _fill_days = (_maxh // 24) if _maxh else FILL_DAYS
                _lim = (_fresh_only.get(key, set()), FRESH_MAX[key]) if key in FRESH_MAX else None
                vids = rank_today(pool, hist, set(), tiers=_tiers, block=block | tired, tired=tired,
                                  limit=_lim)
                if pool:
                    vids = topup(vids, pool, set(), max_age=_fill_days, tired=tired)
                # 🆕 2026-11-28 信頼できる作り手・公式の新着を先頭へ（en/sources.json に載っている棚だけ）。
                #    検索候補は後ろ。新着が取れない日は何も足さない＝従来どおりの棚になる。
                boost = channel_boost(key, skip_top=block | tired)
                _bonly = False                       # この棚を公式の新着だけで作ったか（説明文に使う）
                _bcfg = source_cfg(key) or {}
                if boost and _bcfg.get('boost_only') and len(boost) >= int(_bcfg.get('boost_only_min', 10)):
                    # 🆕 2026-11-28 公式の新着だけで棚を作る（設定 boost_only のある棚＝Anime）。
                    #    検索で拾う分は毎日ちがう無関係動画（ゲームの予告・ファンメイド・他国の作品）が下位に混ざり、
                    #    除外チャンネルを足しても翌日は別のチャンネルが来た。20本に届かなくても、混ぜずに出す
                    #    （内田さん 2026-08-27「20本埋めるより、人が見たいと思うものだけ」）。新着が少ない日
                    #    （boost_only_min 本未満）だけ、従来どおり検索候補を後ろに足す。
                    print('   └ %s: official uploads only (%d videos; search results not mixed in)' % (key, len(boost)))
                    vids = boost[:LIST_N]
                    _bonly = True
                elif boost:
                    _bi = set(v['videoId'] for v in boost)
                    vids = (boost + [v for v in vids if v['videoId'] not in _bi])[:LIST_N]
                    pool = pool + [v for v in boost if v['videoId'] not in set(x['videoId'] for x in pool)]
                alive = set(v['videoId'] for v in pool)
                _ok = [v for v in vids if v.get('views', 0) >= FILL_MIN_VIEWS]
                if len(_ok) >= 10 and len(_ok) < len(vids):
                    print('   └ drop %d videos under %d views (%d -> %d)'
                          % (len(vids) - len(_ok), FILL_MIN_VIEWS, len(vids), len(_ok)))
                    vids = _ok
                vids = demote_used(vids, keep_head=3)
                for v in vids:
                    _used_ids.add(v['videoId'])
                _src = 'search, last %d days' % _fill_days
                if boost:
                    _src = ('new uploads from %d trusted channels (last %d days) first, then ' %
                            (len(source_cfg(key)['channels']), int(source_cfg(key).get('max_hours', 240)) // 24)) + _src
                if FRESH.get(key):
                    _src += ' + new uploads from the last %d days' % min(s[2] for s in FRESH[key])
                how = ('source: %s / order: %s / top3 within %d days'
                       % (_src, _mode_en(_last_mode), _last_top_age))
                if _bonly:
                    # 公式の新着だけで作った日は、検索を使ったと書かない（説明と棚を食い違わせない）
                    how = ('source: new uploads from %d official channels (last %d days) / order: views per hour since upload'
                           % (len(source_cfg(key)['channels']), int(source_cfg(key).get('max_hours', 240)) // 24))
        except Exception as e:                      # 1テーマ失敗で全体を落とさない（JP版と同じ思想）
            print('NG %s: %s' % (label, str(e)[:160]))
            vids = None
        if vids and key not in ('jptrend', OWN_KEY):
            for v in vids:
                v.pop('streak', None)
            for v in vids[:3]:
                _p = prev_streak.get((key, v['videoId']))
                v['streak'] = (_p + streak_step) if _p else 1
        if not vids:
            keep = prev_themes.get(key)
            if keep and keep.get('videos'):
                print('   └ %s carried from the previous build (%d videos, %s)'
                      % (label, len(keep['videos']), keep.get('asof') or prev_updated or 'previous'))
                carried.append(label)
                _asof = keep.get('asof') or prev_updated or data['updated']
                theme = dict(keep, label=label, note=note, asof=_asof,
                             stale=older_than_a_day(_asof, data['updated']),
                             carried_days=int(keep.get('carried_days', 0)) + 1)
                data['themes'].append(theme)
                for v in theme['videos']:
                    newhist[v['videoId']] = v['views']
                continue
            if key not in prev_themes:
                print('SKIP %s（new genre・not fetched yet・will retry next run）' % label)
                pending.append(label)
            else:
                print('EMPTY %s（no carry-over available either）' % label)
                failed.append(label)
            continue
        for v in pool:
            newhist[v['videoId']] = v['views']
        for r, v in enumerate(vids, 1):
            v['rank'] = r
            if v.get('delta') is None:
                prev = hist.get(v['videoId'])
                v['delta'] = (v['views'] - prev) if isinstance(prev, int) else None
            newhist[v['videoId']] = v['views']
        theme = {'key': key, 'label': label, 'note': note, 'videos': vids,
                 'asof': data['updated'], 'stale': False, 'how': how, 'carried_days': 0}
        # 🆕 2026-10-09 棚に出た通算日数を更新する（JP版と同じ）。候補から消えた動画は忘れる。
        #    同じ日の作り直しでは増やさない。今日はじめて出た動画は1日目。
        if key not in ('jptrend', OWN_KEY):
            _sp = prev_shelf.get(key, {})
            _on = set(v['videoId'] for v in vids)
            _sd = dict((vid, n) for vid, n in _sp.items() if vid in alive or vid in _on)
            for vid in _on:
                _sd[vid] = max(1, int(_sp.get(vid, 0)) + streak_step)
            theme['shelf_days'] = _sd
        if key != OWN_KEY:
            _pt = prev_themes.get(key) or {}
            if same_day:
                base = set(_pt['yesterday_ids']) if _pt.get('yesterday_ids') is not None else None
            else:
                base = set(v['videoId'] for v in (_pt.get('videos') or [])) or None
            for v in vids:
                v['new'] = bool(base) and v['videoId'] not in base
            if base is not None:
                theme['yesterday_ids'] = sorted(base)
                theme['new_count'] = sum(1 for v in vids if v.get('new'))
                # 入れ替わりが少ない日が何日続いているか（JP版と同じ・理由は QUIET_NEW の注記）。
                # 新顔が QUIET_NEW 本を超えた日に0へ戻す。同じ日の作り直しでは増やさない。監視が日数で読む。
                _quiet = int(_pt.get('quiet_days') or 0)
                if theme['new_count'] > QUIET_NEW:
                    _quiet = 0
                elif not same_day:
                    _quiet += 1
                theme['quiet_days'] = _quiet
        if key in PINNED:
            try:
                got = hydrate([PINNED[key]['videoId']], drop_vertical=False)
                if got:
                    theme['pinned'] = dict(got[0], lead=PINNED[key]['lead'], note=PINNED[key]['note'])
                    print('   └ pinned: %s' % got[0]['title'][:40])
                else:
                    print('   └ NG pinned: video unavailable')
            except Exception as e:
                print('   └ NG pinned: %s' % str(e)[:80])
        data['themes'].append(theme)
        print('OK %s (%d)' % (label, len(vids)))

    # 棚ごとの新顔の本数を必ず1行で出す（JP版と同じ）。閾値内の日も省略しない＝少ない日が続いても
    # ログから消えない（CLAUDE.md 最上位ルール(-0.4)）。
    print('NEW(en) newcomers per shelf: ' + ' / '.join(
        '%s %s/%d%s' % (t['label'], t.get('new_count', '—'), len(t['videos']),
                        (' (quiet day %d)' % t['quiet_days']) if t.get('quiet_days') else '')
        for t in data['themes'] if t['key'] != OWN_KEY))

    expected = len(jobs) - len(pending)
    if pending:
        print('PENDING(en) %d genres new/not fetched yet: %s' % (len(pending), pending))
    if carried:
        print('CARRIED(en) %d/%d themes carried from previous build: %s' % (len(carried), expected, carried))
    _stuck = [(t['label'], t.get('carried_days', 0)) for t in data['themes'] if t.get('carried_days', 0) >= 1]
    if _stuck:
        print('STALL(en) carry-over days: %s' % ', '.join('%s=%dd' % x for x in sorted(_stuck, key=lambda y: -y[1])))
    if failed:
        print('WARN(en) %d genres empty (tab withheld): %s' % (len(failed), failed))
    if len(data['themes']) < expected - 1:
        print('FATAL(en): only %d/%d themes fetched (failed=%s). Not writing so the live site stays intact.'
              % (len(data['themes']), expected, failed or 'none'))
        sys.exit(1)

    write_json(DATA, data)
    write_json(HIST, newhist)
    pool_save()
    size = render_en(data)
    write_sitemap()
    print('DONE(en) themes=%d videos=%d bytes=%d failed=%s carried=%s' % (
        len(data['themes']), sum(len(t['videos']) for t in data['themes']), size,
        failed or 'none', carried or 'none'))


def render_only_en():
    """EN版の --render-only（API消費ゼロ）。JP版 render_only() と同じ考え方の別関数。"""
    data = read_json(DATA, {'updated': '', 'themes': []})
    size = render_en(data)
    print('RENDER-ONLY(en) bytes=%d themes=%d' % (size, len(data.get('themes', []))))


def render_only():
    """APIを1回も叩かずに index.html だけ作り直す（見た目の調整用・消費0ユニット）。

    テンプレートをいじるたびにフルビルドしていると検索クォータが無駄に減るので、
    描画だけやり直せる口を用意しておく。
    """
    # 台帳(data.json)は main() が並べ終えた最終形なので、ここでは並べ替えずそのまま描く。
    # （以前はここで rank_today を掛け直していたが、旬タブの層や居座り判定を持たないまま
    #   並べ直すので本番と違う画面になっていた。描画確認用の口が本番と違ってはいけない）
    data = read_json(DATA, {'updated': '', 'themes': []})
    hofc = load_hof()
    size = render(data, hofc)
    print('RENDER-ONLY bytes=%d themes=%d' % (size, len(data.get('themes', []))))


def fill_missing():
    """THEMES にあって data.json に無いジャンルだけを取りに行く。

    ジャンルを1つ足すたびにフルビルドすると検索を22回も無駄打ちするので、
    不足分だけ取って既存データにマージする口を用意しておく（1ジャンル200ユニット）。
    """
    if not API_KEY:
        print('FATAL: 環境変数 YT_API_KEY が未設定'); sys.exit(1)
    data = read_json(DATA, None)
    if not data or not data.get('themes'):
        print('FATAL: data.json が読めない/空。--fill-missing は既存台帳への追記専用'); sys.exit(1)
    have = set(t['key'] for t in data.get('themes', []))
    hist = read_json(HIST, {})
    todo = [t for t in THEMES if t[0] not in have]
    if not todo:
        print('不足ジャンルなし'); return
    print('不足 %d ジャンル: %s' % (len(todo), [t[1] for t in todo]))
    added = []
    for key, label, queries, dur, note in todo:
        try:
            hot = key in HOT_KEYS
            pool = theme_videos(queries, dur, window=HOT_FILL_DAYS if hot else FILL_DAYS, key=key)
            vids = rank_today(pool, hist, set(), tiers=HOT_TIERS if hot else NORMAL_TIERS)
        except Exception as e:
            print('NG %s: %s' % (label, str(e)[:140])); continue
        if not vids:
            print('EMPTY %s' % label); continue
        for r, v in enumerate(vids, 1):
            v['rank'] = r
        for v in pool:
            hist[v['videoId']] = v['views']
        data['themes'].append({'key': key, 'label': label, 'note': note,
                               'videos': vids, 'asof': data['updated'], 'stale': False})
        added.append('%s(%d)' % (label, len(vids)))
    # THEMES の並び順に合わせ直す（総合が先頭・うっちーPの歌が末尾は維持）
    order = ['trend'] + [t[0] for t in THEMES] + [OWN_KEY]
    data['themes'].sort(key=lambda t: order.index(t['key']) if t['key'] in order else 999)
    write_json(DATA, data)
    write_json(HIST, hist)
    print('FILL-MISSING 追加=%s' % (added or 'なし'))


def hof_only():
    """殿堂入りキャッシュだけを埋める（初回の一括投入用）。HOF_PER_RUN ジャンルまで。"""
    if not API_KEY:
        print('FATAL: 環境変数 YT_API_KEY が未設定'); sys.exit(1)
    hofc, done = refresh_hof(load_hof(), HOF_PER_RUN)
    save_hof(hofc)
    print('HOF-ONLY 更新=%s / 保有=%d/12ジャンル' % (done or 'なし', len(hofc)))


def _parse_edition():
    """--edition en / --edition=en を拾う。無指定は 'jp'（＝今までと同じ挙動）。"""
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == '--edition' and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith('--edition='):
            return a.split('=', 1)[1]
    return 'jp'


if __name__ == '__main__':
    # configure_edition('jp') は何もしない no-op なので、--edition を渡さない今まで通りの
    # 呼び方（daily.yml の `python build.py` 等）は挙動が1ミリも変わらない。
    configure_edition(_parse_edition())
    if '--render-only' in sys.argv:
        render_only_en() if EDITION == 'en' else render_only()
    elif '--news-only' in sys.argv:
        # 🆕 2026-11-28 ニュースの棚だけを取り直して描き直す（JP=ニュース / EN=Japan News・検索0回）。daily.yml の
        #    日中の回は plan_run が自動でここへ振り分けるが、手動でも呼べる。
        news_only()
    elif '--hof-only' in sys.argv:
        if EDITION == 'en':
            print('EN版に殿堂入りタブは無いので --hof-only は何もしない')
        else:
            hof_only()
    elif '--fill-missing' in sys.argv:
        fill_missing()
    else:
        main_en() if EDITION == 'en' else main()
