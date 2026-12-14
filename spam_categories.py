"""
迷惑メール.jp の項目（大分類 -> 小分類）と、URLの対応。

大分類の番号は source_genres.source_genre_id と同じ。迷惑メールの送信元ジャンルは、
ここで選んだ大分類がそのまま入る。
小分類のURLは https://meiwakumail.jp/keywords/<slug>/ 。
slug はサイト（https://meiwakumail.jp/all-service/）のURLのまま（"vasa-card" もサイト側の表記）。
"""

CATEGORIES: dict[int, tuple[str, list[tuple[str, str]]]] = {
    1: ("EC・通販・フリマ・オークション", [
        ("Amazon", "amazon"), ("メルカリ", "mercari"), ("Yahoo!ショッピング", "yahoo-shopping"),
    ]),
    2: ("デジタルコンテンツ", [
        ("ビデオオンデマンド", "video-on-demand"), ("Netflix", "netflix"),
    ]),
    3: ("キャッシュレス決済", [
        ("PayPay", "paypay"), ("Paidy", "paidy"), ("PayPal", "paypal"), ("AEON Pay", "aeon-pay"),
    ]),
    4: ("クレジットカード", [
        ("三井住友カード", "smbc-card"), ("イオンカード", "aeon-card"), ("JCBカード", "jcb-card"),
        ("アメリカン・エキスプレス", "american-express"), ("セゾンカード", "saison-card"),
        ("Mastercard", "master-card"), ("楽天カード", "rakuten-card"), ("VISAカード", "vasa-card"),
        ("エポスカード", "epos-card"), ("ビューカード", "view-card"), ("楽天e-NAVI", "rakuten-enavi"),
        ("オリコカード", "oricocard"), ("TS CUBIC CARD", "ts-cubic-card"),
        ("VJAグループカード", "vja-group-card"),
    ]),
    5: ("金融・保険", [
        ("JAネットバンク", "jabank"), ("三菱UFJ銀行", "mufg-bank"), ("りそな銀行", "resona-bank"),
        ("マネックス証券", "monex"), ("SBI証券", "sbi-securities"),
        ("全国労働金庫協会", "labour-bank"), ("三井住友銀行", "mitsuisumitomo-bank"),
        ("全国信用金庫協会", "national-association-shinkin-bank"),
        ("セントラル銀行", "central-bank"), ("アイフル", "aiful"), ("イオン銀行", "aeonbank"),
        ("農業協同組合", "%e8%be%b2%e6%a5%ad%e5%8d%94%e5%90%8c%e7%b5%84%e5%90%88"),
        ("楽天銀行", "rakuten-bank"), ("プロミス", "%e3%83%97%e3%83%ad%e3%83%9f%e3%82%b9"),
        ("第一生命", "dai-ichi-life"), ("みずほ銀行", "mizuho-bank"),
        ("大和証券", "daiwa-securities"), ("GMOあおぞらネット銀行", "gmo-aozora-bank"),
    ]),
    6: ("通信事業者", [
        ("NTTドコモ", "ntt-docomo"), ("au", "au"), ("ぷらら", "plala"), ("NTT", "ntt"),
        ("KDDI", "kddi"), ("ソフトバンク", "softbank"), ("BIGLOBE", "biglobe"),
    ]),
    7: ("人材・求人", [
        ("仕事斡旋", "job-placement"),
        ("アルバイト", "%e3%82%a2%e3%83%ab%e3%83%90%e3%82%a4%e3%83%88"),
    ]),
    8: ("配送・物流", [
        ("ヤマト運輸", "yamato-transport"), ("宅配", "delivery-company"),
        ("佐川急便", "sagawa-transport"), ("郵便局", "post-office"),
    ]),
    9: ("公的機関・公共団体", [
        ("国税庁", "national-tax-agency"), ("日本年金機構", "nenkin"), ("国勢調査", "census"),
        ("NHK", "nhk"), ("デジタル庁", "digital-agency"),
    ]),
    10: ("ITサービス・ソフトウェア", [("Apple", "apple")]),
    11: ("公共料金・インフラ", [
        ("東京電力エナジーパートナー", "tepco-energy-partner"), ("東京ガス", "tokyo-gas"),
    ]),
    12: ("交通", [
        ("えきねっと", "eki-net"),
        ("ANAマイレージクラブ",
         "ana%e3%83%9e%e3%82%a4%e3%83%ac%e3%83%bc%e3%82%b8%e3%82%af%e3%83%a9%e3%83%96"),
        ("ETC利用照会サービス", "etc-meisai"), ("ETCマイレージ", "etc-mileage"),
        ("JR西日本", "jr-west"), ("JAL", "jal"),
    ]),
}
