# sql_guard — Sorgu Doğrulama ve Sandbox Modülü (Rol 3)

COME381 Text-to-SQL projesinin **güvenlik, hata kontrolü ve doğrulama katmanı**.
LLM'in (Rol 1) ürettiği SQL'i önce SQLGlot ile statik olarak denetler, geçerse
izole bir ortamda (sandbox) çalıştırır ve sonucu Rol 4'ün değerlendirme
betiklerinin kullanabileceği yapıda döndürür.

```
LLM çıktısı ──► temizleme ──► SQLGlot doğrulama ──► sandbox'ta çalıştırma ──► sonuç
 (Rol 1)                         │ hatalı                  │ timeout / engel
                                 ▼                         ▼
                            "rejected"          "timeout" / "blocked" / "runtime_error"
```

## Kurulum

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
pip install -e ".[dev]"           # PostgreSQL için: pip install -e ".[dev,postgres]"
pytest                            # 76 test
```

## Kullanım (diğer roller için)

```python
from sql_guard import QueryGuard, Schema

guard = QueryGuard.default()                        # mock şema + SQLite sandbox
# guard = QueryGuard.default(Schema.from_json("schema.json"))   # Rol 2'nin şeması

r = guard.run(llm_output)       # LLM'in ham çıktısı (```sql bloğu olabilir)
r.status                        # "ok" | "rejected" | "blocked" | "timeout" | "runtime_error"
r.sql                           # temizlenmiş SQL
r.validation.errors             # [ValidationIssue(code=ErrorCode.UNKNOWN_COLUMN, message=...)]
r.execution.columns, r.execution.rows   # Rol 4: execution accuracy için
r.execution.elapsed_ms, r.total_ms      # Rol 4: latency için
r.to_dict()                     # JSON'a yazılabilir sözlük
```

Sadece doğrulama: `guard.validate(sql)` → `ValidationResult` (`.ok`, `.errors`, `.tables`).

Rol 1 için ipucu: `schema.describe()` şemayı prompt'a konabilecek düz metin olarak verir.

### Komut satırı

```bash
python -m sql_guard "SELECT name FROM products LIMIT 3"
python -m sql_guard --validate-only "DROP TABLE orders"
python -m sql_guard --json --schema schema.json "SELECT ..."
python -m sql_guard --postgres "postgresql://llm_reader:...@localhost/shop" "SELECT ..."
```

## Doğrulama adımları

Her adım bir öncekinin geçmesini gerektirir; ilk hatada durur.

| # | Kontrol | Hata kodu | Örnek |
|---|---|---|---|
| 1 | Boş girdi | `EMPTY` | `""` |
| 2 | PostgreSQL sözdizimi | `SYNTAX_ERROR` | `SELEC * FROM x` |
| 3 | Tek ifade | `MULTIPLE_STATEMENTS` | `SELECT 1; DROP TABLE x` |
| 4 | Sadece okuma | `NOT_READ_ONLY` | `DELETE`, `UPDATE`, `DROP`, `SELECT INTO`, `FOR UPDATE`, CTE içinde `DELETE` |
| 5 | Tehlikeli fonksiyonlar | `FORBIDDEN_FUNCTION` | `pg_sleep`, `pg_read_file`, `dblink` |
| 6 | Tablo şemada var mı | `UNKNOWN_TABLE` | `users`, `pg_catalog.pg_user` |
| 7 | Sütun var mı / belirsiz mi | `UNKNOWN_COLUMN`, `AMBIGUOUS_COLUMN` | `SELECT nme ...`, iki tabloda da olan `customer_id` |

## Sandbox

Doğrulayıcıdan geçse bile sorgu veritabanı seviyesinde **ikinci kez** kısıtlanır
(defense in depth):

- **SQLiteSandbox** (varsayılan, kurulum gerektirmez): şema + örnek veri bellekte
  oluşturulur, PostgreSQL SQL'i SQLGlot ile SQLite'a çevrilir. `PRAGMA query_only`
  ve bir authorizer ile yazma/ATTACH/PRAGMA engellenir; süre sınırı (varsayılan 2 sn)
  ve satır sınırı (varsayılan 1000) vardır.
- **PostgresSandbox**: her sorgu `READ ONLY` transaction içinde, `statement_timeout`
  ile çalışır ve sonunda daima `ROLLBACK` yapılır. Sadece `SELECT` yetkisi olan bir
  kullanıcıyla bağlanılması önerilir (bkz. `sandbox.py` içindeki SQL).

## Şema

`data/mock_schema.json` Rol 2'nin gerçek şeması gelene kadar kullanılan sahte bir
e-ticaret şemasıdır (customers, categories, products, orders, order_items). Gerçek
şema aynı JSON formatında verildiğinde kodda değişiklik gerekmez.

## Bilinen sınırlamalar

- PostgresSandbox, bilgisayarda PostgreSQL kurulu olmadığı için henüz gerçek bir
  sunucuda test edilmedi; testler SQLite sandbox ile çalışıyor.
- SQLite'a çeviri her PostgreSQL özelliğini desteklemez (ör. bazı tarih/JSON
  fonksiyonları). Bu durumda sonuç `runtime_error` olur; nihai deneylerde
  PostgresSandbox kullanılmalı.
- Tip uyumsuzlukları (ör. metin ile sayı karşılaştırma) statik olarak değil,
  çalıştırma sırasında yakalanır.
