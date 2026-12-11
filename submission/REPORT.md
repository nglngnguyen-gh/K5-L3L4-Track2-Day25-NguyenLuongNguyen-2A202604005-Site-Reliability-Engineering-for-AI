# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyen Luong Nguyen · MSSV: 2A202604005 · Máy đo: Intel64 Family 6 Model 142 (GenuineIntel), 8 lõi logic, Windows 11 Pro 10.0.26300, Python 3.15.2

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`. Số "trước" (bản policy khởi đầu, hoặc trước khi làm phần C) nằm trong `results/before/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT:

- **Khả dụng** = số request trả `200` / tổng số request hợp lệ (bỏ `401` vì đó là lỗi của client). SLO: 99% trong 30 ngày.
- **TTFT** (time to first token) = thời gian từ lúc gateway nhận request tới token đầu tiên. SLO: p95 ≤ 800 ms. Một request chỉ tính là "good" khi vừa trả `200` vừa có TTFT ≤ 800 ms.
- **TPOT** (time per output token) = (thời điểm token cuối − token đầu) / (số token − 1). Chỉ theo dõi, chưa đặt SLO.

Lý do tách: với LLM có stream, một con số "latency" duy nhất trộn lẫn hai hiện tượng khác nhau. TTFT phản ánh **hàng đợi, admission, retry và prefill**: đó là thứ người dùng cảm nhận là "agent có phản hồi không", và là thứ gateway điều khiển được. TPOT phản ánh **tốc độ decode** của model, gần như không đổi theo tải (baseline: p50 8,84 ms, p95 9,98 ms, `results/baseline.json`). Tổng latency lại tỉ lệ với số token đầu ra, tức phụ thuộc câu trả lời dài hay ngắn chứ không phải hệ thống khoẻ hay yếu. Trong toàn bộ lab, khi quá tải thì TTFT tăng vọt (tới 5,2 s ở 28 req/s, `results/before/ramp.csv`) trong khi TPOT không đổi. Vì vậy TTFT là SLI đúng để đặt SLO.

Giữ nguyên `slo.json` (800 ms, 99%, 30 ngày): baseline đạt thoải mái (p95 209 ms), nên SLO này còn chỗ cho retry và fallback mà không quá lỏng.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`:

Từ `results/baseline.requests.jsonl`: 137 request, cả 137 trả `200`. Sắp xếp `ttft_ms` tăng dần:

- Phương pháp nearest-rank: chỉ số ⌈0,95 × 137⌉ = 131 → **209,3 ms**, khớp đúng `ttft_ms.p95 = 209.3` trong `results/baseline.json`.
- Phương pháp nội suy tuyến tính: 202,3 ms. Lệch khoảng 7 ms do cách nội suy; harness dùng nearest-rank.

p95 209,3 ms ≪ 800 ms, success 1,0 → `meets_slo: true`.

**A3.** Error budget 30 ngày:

- Theo thời gian: 30 × 1440 = 43.200 phút × 1% = **432 phút** (7,2 giờ) được phép "hỏng hoàn toàn".
- Theo request ở 300 req/phút: 43.200 × 300 = 12.960.000 request × 1% = **129.600 request lỗi**.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook (success / p95 TTFT ms / amplification):

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 166,8 / 1,0 | 0,0 / — / 1,0 | 0,8519 / 204,9 / 1,0 |
| retry + breaker + fallback + phần C (`results/chaos.json`) | **1,0 / 275,5 / 1,29** | **1,0 / 532,4 / 1,406** | 0,963 / 3207,3 / 1,469 |

Thứ tự làm và điều quan sát được ở các lần chạy trung gian (không lưu thành tệp, nên chỉ ghi định tính):

1. **Chỉ thêm retry** (`max_attempts = 4`, backoff full jitter, `is_retryable`): `errors` lên success 1,0, nhưng `outage` vẫn success 0 và amplification nhảy lên 4,0. Retry vào một model đã chết chỉ nhân tải lên 4 lần mà không cứu được request nào. Đây là lý do cần breaker.
2. **Thêm circuit breaker + `fallback_model = "fallback-small"`**: `outage` lên success 1,0, `fallback_share` = 1,0, amplification giảm về 1,406. Sau 5 lỗi liên tiếp breaker mở, gateway đi thẳng sang fallback mà không tốn thêm lần gọi vào model chết.
3. **Thêm phần C**: lần thử đầu với `tenant_rate_per_s = 6` làm `errors`/`outage` tụt xuống 0,942 vì bucket chặn nhầm chính `shop` (gửi 8 req/s). Nâng lên 10/s và burst 20 thì phục hồi về 1,0 (bảng trên).

Cả `errors` và `outage` đạt success ≥ 0,97, và amplification lớn nhất (1,469) ≤ 1,6.

Circuit breaker ([policy.py](policy.py)): ba trạng thái closed → open (sau `breaker_failure_threshold = 5` lỗi liên tiếp) → half_open (sau `breaker_reset_s = 2` s, cho đúng một request thăm dò) → closed nếu thăm dò thành công, hoặc quay lại open nếu thất bại. Có khoá vì gateway đa luồng. Nếu request thăm dò không báo kết quả, sau `reset_s` sẽ cho một request thăm dò mới để breaker không kẹt mãi ở half_open.

**B2.** Status được retry và lý do:

- **Retry `429`**: rate limit là tạm thời. Provider gửi kèm `retry-after` nên gateway chờ đúng khoảng đó (giới hạn tối đa `BACKOFF_CAP_S = 1` s) thay vì đoán.
- **Retry `5xx`** (`500`, `502`, `503`, `504`): lỗi phía server, thường thoáng qua (kịch bản `errors` là 20% `503` ngẫu nhiên). `504` là timeout của chính gateway.
- **Không retry các `4xx` còn lại** (`400`, `401`, `403`, `404`, `413`...): bản thân request sai, gửi lại vẫn nhận đúng câu trả lời đó, chỉ tốn thêm tải.

Backoff: `min(1 s, 0,1 s × 2^(attempt−1))`, nhân với full jitter (chọn ngẫu nhiên đều trong khoảng [0, mức trần]) để các client không retry đồng loạt cùng lúc. Với 503 ngẫu nhiên, lần retry đầu chờ trung bình 50 ms, nên p95 TTFT của `errors` chỉ tăng từ 166,8 lên 275,5 ms, vẫn xa ngưỡng 800 ms.

Retry không tự nó là đủ: số lần gọi provider tăng 1,29 lần ở `errors`, và nếu không có breaker thì tăng 4 lần ở `outage`. Đó là lý do breaker là điều kiện bắt buộc đi kèm retry.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:

Retry làm success tăng (0,8519 → 0,963) nhưng **good_rate lại giảm** (0,8519 → 0,8148) và p95 TTFT tăng từ 204,9 ms lên 3207,3 ms (`results/chaos.json`). Lý do: tôn trọng `retry-after` biến một lỗi `429` nhanh thành một thành công chậm. Chờ tới 1 s mỗi lần, cộng lại có thể lên tới 3 s qua 3 lần retry. Kết quả vẫn là `200` nhưng trượt ngưỡng 800 ms, nên không tính là "good".

Không tôn trọng `retry-after` thì còn tệ hơn: retry sớm chỉ nhận thêm `429`, đốt thêm quota ITPM và tăng amplification. Hướng đúng là **giới hạn tổng thời gian retry theo budget TTFT**: nếu `retry-after` lớn hơn phần thời gian còn lại trước mốc 800 ms thì chuyển sang fallback ngay, hoặc trả `429` sớm để client tự quyết. Hook `backoff_delay` hiện tại không biết request đã tốn bao nhiêu thời gian, nên trong lab có thể xấp xỉ bằng cách giảm `max_attempts` hoặc `BACKOFF_CAP_S`. Mình giữ cấu hình hiện tại vì CP2 ưu tiên success rate, và với người dùng CSKH, một câu trả lời chậm 3 s vẫn tốt hơn một lỗi.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`:

`tenant_rate_per_s = 10`, `tenant_burst = 20`. Ràng buộc:

- **Cận dưới**: một tenant bình thường được gửi tới 8 req/s (các kịch bản chaos), và đến theo phân phối Poisson nên có lúc dồn cục. Thử 6/s, burst 10 thì `shop` bị chặn nhầm 4 request trong `errors`, success tụt xuống 0,942. Vậy rate phải lớn hơn 8, và burst khoảng 2 giây tải để hấp thụ dao động.
- **Cận trên**: `noisy` gửi 30 req/s trong khi capacity khoảng 16 req/s (D1). Rate 10 cắt `noisy` xuống còn khoảng 1/3: 186/305 request của `noisy` bị trả `429 tenant_rate_limit` (`results/fairness.requests.jsonl`).

Bucket không cần bảo vệ tổng capacity: 3 tenant × 10 = 30 req/s vẫn vượt 16. Việc đó do `max_inflight` lo. Bucket chỉ đảm bảo không tenant nào chiếm hết phần chung.

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:

| | trước (`results/before/fairness.json`) | sau (`results/fairness.json`) |
|---|---|---|
| `shop` success / good_rate / p95 TTFT | 1,0 / **0,1111** / 12.116,9 ms | 0,9444 / **0,9444** / 359,8 ms |
| `noisy` success / good_rate / p95 TTFT | 0,9967 / 0,0656 / 11.644,6 ms | 0,3541 / 0,3541 / 491,8 ms |

Bản trước "thành công" gần 100% nhưng gần như không request nào hữu ích: mọi request đều xếp hàng tới 12 s. Theo SLO, một câu trả lời sau 12 s là lỗi. Sau khi sửa, success của `shop` giảm nhẹ (2 request bị shed) nhưng **good_rate tăng từ 0,11 lên 0,94**. Ngay cả `noisy` cũng có good_rate cao hơn (0,07 → 0,35), vì những request được nhận đều chạy kịp.

`should_shed`: trả `503` ngay khi `inflight ≥ max_inflight = 12`, hoặc khi p95 TTFT gần đây > 700 ms trong lúc `inflight ≥ 6`. Điều kiện `inflight ≥ 6` giữ cho các request vẫn hoàn thành và cửa sổ p95 tiếp tục được cập nhật; nếu không có nó, gateway có thể shed mãi mãi. Fail fast tốt hơn xếp hàng vì client nhận lỗi sau vài ms và có thể retry sang chỗ khác. Request xếp hàng thì vừa trượt SLO, vừa giữ slot, làm cả hàng đợi phía sau chậm theo.

**C3.** Token bucket khi có nhiều replica và bản production:

Bucket trong [policy.py](policy.py) là bộ nhớ trong một tiến trình. Với N replica sau load balancer, mỗi replica có bucket riêng, nên giới hạn thực tế thành N × 10 req/s, và lệch nhau nếu load balancer phân tải không đều. Các cách xử lý:

1. **Bucket dùng chung**, ví dụ Redis với script Lua thực thi nguyên tử (thuật toán GCRA hoặc token bucket). Chính xác, nhưng mỗi request tốn thêm một vòng gọi mạng, và Redis thành điểm phụ thuộc: cần quyết định fail-open hay fail-closed khi Redis chết.
2. **Chia hạn mức theo replica** (rate/N), cập nhật N từ service discovery. Rẻ, nhưng không chính xác khi tải lệch.
3. **Dịch vụ rate limit toàn cục** (ví dụ global rate limit service của Envoy), có cache cục bộ để giảm độ trễ.

Ở production nên giới hạn theo **token** (input + output tokens/phút) chứ không chỉ theo số request, vì provider tính quota theo ITPM/OTPM và một request 8k token tốn gấp hàng trăm lần request 20 token. Hạn mức nên cấu hình riêng cho từng tenant theo hợp đồng, và trả `429` kèm `retry-after` để client biết khi nào thử lại.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered:

| offered (req/s) | 4 | 8 | 12 | 16 | 20 | 24 | 28 |
|---|---|---|---|---|---|---|---|
| goodput trước (`results/before/ramp.csv`) | 3,5 | 6,33 | 11,83 | **16,33** | 6,67 | 7,0 | 3,17 |
| p95 TTFT trước (ms) | 153,3 | 217,9 | 390,4 | 805,6 | 1707,7 | 3154,4 | 5247,7 |
| goodput sau (`results/ramp.csv`) | 3,5 | 6,33 | 11,83 | 16,33 | 16,33 | 16,67 | **16,83** |
| p95 TTFT sau (ms) | 153,9 | 192,3 | 393,7 | 458,6 | 512,0 | 504,0 | 498,2 |

Đầu gối nằm ở khoảng **16 req/s** cả trước lẫn sau (`first_step_below_slo_rps = 16` trong `results/ramp_meta.json`). Capacity của provider không đổi; policy không tạo thêm slot decode. Khác biệt là điều xảy ra **sau** đầu gối:

- Trước: goodput sụp còn 3,17 req/s ở 28 req/s (19% đỉnh), vì hàng đợi dài làm mọi request trượt 800 ms. Đây là kiểu sụp đổ do tắc nghẽn.
- Sau: goodput giữ phẳng ở 16,33–16,83 req/s. Ở 28 req/s đạt 16,83 = 100% `max_goodput_rps` (16,83), vượt xa ngưỡng 80%. Phần tải dư bị shed ngay, nên p95 TTFT của các request được nhận giữ quanh 500 ms.

**D2.** Kiểm Little's law (L = λ · W):

- Baseline (`results/baseline.requests.jsonl`): λ = 137 request / 15 s ≈ 9,1 req/s; W = `total_ms` trung bình = 0,415 s → L ≈ 3,8 request đồng thời. Con số này dưới 6 slot decode của `main-large`, khớp với việc baseline không xếp hàng (p95 TTFT 209 ms, gần mức TTFT trung bình khi không tải).
- Ở đầu gối: λ ≈ 16,3 req/s × W ≈ 0,415 s ≈ **6,8 request đồng thời**, xấp xỉ 6 slot decode của `main-large`. Nói cách khác, đầu gối là lúc mọi slot bận liên tục; thêm tải nữa chỉ làm hàng đợi dài ra, tức W tăng, không làm throughput tăng.
- Từ đó chọn `max_inflight = 12`: khoảng 6 request đang decode, cộng hàng đợi khoảng 6 request. Mỗi request xếp hàng chờ thêm khoảng 0,415 / 6 ≈ 70 ms, nên 6 request xếp hàng thêm khoảng 400 ms vào TTFT, vẫn dưới 800 ms. Đo thực tế: p95 TTFT sau đầu gối khoảng 500 ms (`results/ramp.csv`), khớp ước lượng.

**D3.** Số replica cho 60 req/s và giả định:

Mỗi "đơn vị capacity" (một gateway + capacity provider tương ứng: 6 slot `main-large`) cho goodput tối đa khoảng 16,5 req/s. Tính toán:

- Tối thiểu theo lý thuyết: 60 / 16,5 ≈ 3,6 → 4 đơn vị, nhưng khi đó mọi đơn vị chạy đúng ở đầu gối, không còn đệm.
- Mục tiêu sử dụng khoảng 70% để chịu được dao động Poisson và đỉnh ngắn: 60 / (16,5 × 0,7) ≈ 5,2 → 6 đơn vị.
- Cộng N+1 để chịu được mất một replica hoặc một vùng mà vẫn giữ SLO: **7 đơn vị**.

Giả định:

1. Nút cổ chai là slot decode của provider, không phải CPU của gateway. Thêm replica gateway mà không tăng quota/slot phía provider thì không tăng được capacity.
2. Phân bố độ dài prompt và output giống trong lab (W ≈ 0,415 s). Câu trả lời dài hơn sẽ làm W tăng và capacity giảm tỉ lệ thuận.
3. Load balancer phân tải đều, và tải không tập trung vào một tenant (rate limit theo tenant cần dùng chung giữa các replica, xem C3).
4. Không tính tới việc fallback dùng thêm 12 slot của `fallback-small`. Đó là đệm cho lúc sự cố, không phải capacity thường trực.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule ([alerts.json](alerts.json)):

Một rule chỉ bắn khi burn rate vượt ngưỡng **ở cả cửa sổ dài lẫn cửa sổ ngắn**. % budget tiêu trong cửa sổ dài = ngưỡng × cửa sổ dài / 43.200 phút.

| Rule | Mức | Cửa sổ dài / ngắn | Ngưỡng burn | % budget trong cửa sổ dài |
|---|---|---|---|---|
| `fast-burn-1h` | page | 60 / 5 phút | 14,4× | 14,4 × 60 / 43.200 = **2%** |
| `slow-burn-6h` | page | 360 / 30 phút | 6× | 6 × 360 / 43.200 = **5%** |
| `chronic-3d` | ticket | 4320 / 360 phút | 1× | 1 × 4320 / 43.200 = **10%** |

Bộ ngưỡng này theo Google SRE Workbook (*Alerting on SLOs*, cách 6). Cửa sổ ngắn bằng 1/12 cửa sổ dài, để alert tắt nhanh khi sự cố đã hết.

Kết quả replay 30 ngày (`results/alerts.json`), so với rule khởi đầu (page khi burn > 1× trên 5 phút, `results/before/alerts.json`):

| Sự cố | Budget tiêu | Kỳ vọng | Rule khởi đầu | Rule mới |
|---|---|---|---|---|
| `fast_burn` (25% lỗi, 1 giờ) | 4,66% | page | page sau 0 phút | **page sau 34 phút** |
| `slow_burn` (8% lỗi, 6 giờ) | 2,40% | page | page sau 0 phút | **page sau 273 phút** |
| `blip` (30% lỗi, 3 phút) | 0,29% | không báo | ❌ page | **không báo** |
| `chronic` (2% lỗi, 3 ngày) | 19,13% | ticket | ❌ page sau 4 phút | **ticket sau 2200 phút**, không page |
| Page nhiễu (spike 1 phút 5%) | — | 0 | ❌ 5 | **0** |

Rule khởi đầu bắt mọi thứ ngay lập tức nhưng page cả `blip`, `chronic` và 5 spike nhiễu: tổng cộng ít nhất 9 đợt page (4 sự cố + 5 nhiễu), trong đó chỉ 2 đợt đáng page. Rule mới bắt đủ 3 sự cố thật, đúng mức độ, và không page nhiễu.

Cái giá là **độ trễ phát hiện**. `fast_burn` mất 34 phút vì trung bình 1 giờ phải đạt 14,4×, mà với 25× thì cần khoảng 60 × 14,4 / 25 ≈ 35 phút. `slow_burn` mất 273 phút, cũng đúng như tính toán: 360 × 6 / 8 = 270 phút. Nếu cần phát hiện `fast_burn` sớm hơn, có thể thêm một rule như 5 phút / 1 phút ở ngưỡng khoảng 20×, nhưng phải chạy lại replay để chắc nó không page `blip` (30× trong 3 phút sẽ vượt ngưỡng đó).

**E2.** Runbook cảnh báo page nhanh (`fast-burn-1h`):

> **Ý nghĩa:** trong 1 giờ qua, gateway CSKH tiêu error budget nhanh gấp ≥ 14,4 lần mức bền vững, và 5 phút gần nhất vẫn đang cháy. Nếu giữ tốc độ này, budget 30 ngày hết trong khoảng 2 ngày. Mỗi giờ để yên tốn ít nhất 2% budget.
>
> **1. Xác nhận (≤ 5 phút)**
> - Mở dashboard SLO: tỉ lệ lỗi và p95 TTFT 1 giờ / 5 phút, chia theo `tenant`, `status`, `reason`, `gen_ai.request.model`.
> - Trong log JSON (`*.requests.jsonl`) hoặc trace, lọc `status != 200` và đếm theo `reason`: `provider_503`, `provider_429`, `breaker_open`, `shed`, `tenant_rate_limit`.
>
> **2. Phân loại và giảm thiểu**
> - **`provider_5xx` hoặc `breaker_open` trên `main-large`**: provider gặp sự cố. Kiểm tra `fallback_share` có tăng không. Nếu fallback cũng lỗi, kiểm tra trang trạng thái của provider và mở ticket với provider. Có thể chuyển hẳn `primary_model` sang `fallback-small` bằng config và thông báo cho các tenant rằng chất lượng đang giảm.
> - **`provider_429`**: hết quota ITPM. Kiểm tra tenant nào tăng tải bất thường. Hạ `tenant_rate_per_s` cho tenant đó, hoặc xin nâng quota từ provider.
> - **`shed` hoặc `tenant_rate_limit` tăng vọt**: quá tải. Kiểm tra goodput có phẳng ở khoảng 16 req/s mỗi đơn vị không. Thêm replica hoặc capacity (xem D3). **Không** nới `max_inflight`: nới ra chỉ đổi lỗi nhanh thành lỗi chậm.
> - **Lỗi bắt đầu ngay sau một lần deploy hoặc đổi config**: rollback trước, điều tra sau.
>
> **3. Không làm**
> - Không tăng `max_attempts` để "chữa cháy": retry nhân tải lên một provider đang yếu (amplification có thể lên 4×).
> - Không tắt alert khi chưa hiểu nguyên nhân.
>
> **4. Leo thang và đóng sự cố**
> - Sau 30 phút chưa giảm thiểu được thì gọi incident commander và kênh của provider.
> - Cập nhật trạng thái cho các tenant mỗi 30 phút.
> - Đóng khi burn 5 phút < 1× trong ít nhất 30 phút. Ghi lại % budget đã tiêu, và viết postmortem nếu tiêu > 2%.

**E3.** Postmortem sự cố `fast_burn` (không đổ lỗi):

> **Lưu ý:** đây là sự cố trong dữ liệu mô phỏng của lab. Thời gian, tỉ lệ lỗi, độ trễ page và % budget lấy từ `results/alerts.json` và cấu hình `INCIDENTS` trong `lab.py`. Dữ liệu mô phỏng không ghi nguyên nhân, nên phần nguyên nhân dưới đây là **giả định** để luyện cách viết.
>
> **Tóm tắt.** Ngày thứ 6 của chu kỳ 30 ngày (phút 7800, khoảng 10:00 theo đồng hồ mô phỏng, khung giờ cao điểm khoảng 300 req/phút), gateway CSKH trả lỗi cho khoảng 25% request trong 60 phút, tiêu **4,66% error budget** 30 ngày. Alert `fast-burn-1h` page sau **34 phút**. Không mất dữ liệu.
>
> **Ảnh hưởng.** Khoảng 1/4 lượt chat của cả ba tenant (`shop`, `bank`, `batch`) nhận lỗi trong 1 giờ, tức khoảng 4.500 request trên khoảng 18.000. Người dùng cuối thấy agent CSKH "không trả lời" và phải gửi lại.
>
> **Dòng thời gian (đồng hồ mô phỏng)**
> - 10:00: tỉ lệ lỗi tăng từ khoảng 0,1% lên khoảng 25%.
> - 10:00–10:34: burn 5 phút đã vượt 14,4× nhưng burn 1 giờ chưa vượt. Chưa có alert (theo thiết kế, để lọc nhiễu).
> - 10:34: `fast-burn-1h` page người trực.
> - 10:34–11:00: (giả định) người trực theo runbook E2, thấy lỗi chủ yếu là `provider_503` trên `main-large`.
> - 11:00: tỉ lệ lỗi về lại mức nền. Alert tự tắt khi burn 5 phút về dưới ngưỡng.
>
> **Nguyên nhân (giả định).** Provider trả `503` ngắt quãng cho khoảng 25% request vào `main-large`. Lỗi không liên tục nên breaker (mở sau 5 lỗi **liên tiếp**) hiếm khi mở, và request không được chuyển sang fallback. Retry cứu được một phần nhưng không đủ: với xác suất lỗi 25% mỗi lần, vẫn còn những request lỗi đủ 4/4 lần.
>
> **Điều làm tốt.** Alert page đúng một lần, không page nhiễu. Retry giới hạn amplification ở mức chịu được. Runbook chỉ thẳng tới phân loại theo `reason`.
>
> **Điều cần cải thiện.**
> 1. Phát hiện chậm 34 phút. Gần 60% thời gian sự cố trôi qua trước khi có người biết, tương ứng khoảng 2,6% budget.
> 2. Breaker chỉ đếm lỗi liên tiếp, nên mù trước lỗi ngắt quãng có tỉ lệ cao.
>
> **Hành động (có người chịu trách nhiệm và hạn chót trong thực tế)**
> 1. Đổi breaker sang đếm **tỉ lệ lỗi trong cửa sổ trượt** (ví dụ mở khi > 20% trên 20 lần gọi gần nhất), để lỗi 25% ngắt quãng cũng kích hoạt fallback. Kiểm chứng bằng `make chaos`.
> 2. Thử thêm rule page nhanh (cửa sổ ngắn, ngưỡng cao hơn), chạy lại `make burn` để chắc không page `blip` và `noise_pages` vẫn = 0.
> 3. Thêm panel `fallback_share` và `breaker state` vào dashboard SLO.

## Ghi chú dùng AI

Dùng Claude Code (Claude Opus 5.5) trong VS Code làm trợ lý. AI đã:

- Viết các hook trong `submission/policy.py` (backoff có jitter, `is_retryable`, circuit breaker, token bucket, `should_shed`) và chọn tham số qua nhiều lần chạy đo. Ví dụ: thử `tenant_rate_per_s = 6`, thấy chặn nhầm `shop` trong chaos, rồi nâng lên 10.
- Viết `submission/alerts.json` theo bộ ngưỡng của Google SRE Workbook và kiểm bằng `make burn`.
- Phát hiện lỗi labkit báo "tệp frozen bị sửa" thực chất do Git trên Windows đổi LF thành CRLF (`core.autocrlf=true`). Đã sửa bằng `git config --local core.autocrlf false` và checkout lại các tệp đó.
- Soạn báo cáo này từ các tệp trong `results/`.

Mọi con số đều trích từ các tệp trong `results/` sinh bởi `lab.py all`, trừ các quan sát trung gian ở B1 (đã ghi rõ là không lưu tệp). Phần nguyên nhân trong postmortem E3 là giả định vì dữ liệu mô phỏng không ghi nguyên nhân. Sinh viên chịu trách nhiệm kiểm tra lại các lập luận và số liệu trước khi nộp.
