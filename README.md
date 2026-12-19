# 7CAST Professional Restreamer — Multi-quality HLS + Optional RTMP(S)

لوحة إعادة بث متعددة القنوات باستخدام FastAPI وFFmpeg.

## الميزات
- إدخال مصادر HLS/M3U8 وDASH/MPD وHTTP(S) وRTSP(S) وغيرها مما يدعمه FFmpeg.
- إنشاء Master Playlist متعدد الجودات (Adaptive Bitrate HLS) لكل قناة.
- اختيار أكثر من جودة: 144p و240p و360p و480p و720p و1080p و1440p.
- رابط M3U8 رئيسي واحد يضم الجودات ويترك للمشغل اختيار الجودة تلقائياً.
- إخراج RTMP أو RTMPS اختياري بالتزامن مع HLS.
- تعديل اسم القناة والمصدر والجودات وHeaders ووجهة RTMP من لوحة التحكم.
- علامة مائية نصية قابلة للتخصيص باستخدام خط Zain العربي.
- إعدادات الترميز: Ultrafast/Superfast/Veryfast/Faster، عدد Threads، وFPS.
- ملفات معدل بت اقتصادي/متوازن/جودة أعلى لتقليل أو رفع استهلاك النطاق.
- إحصائيات CPU/RAM والشبكة والمشاهدين النشطين حسب IP لطلبات HLS.
- حفظ القنوات وملفات HLS والسجلات داخل `/data`.

## روابط HLS
- Master: `/hls/CHANNEL_ID/index.m3u8`
- Variants: `/hls/CHANNEL_ID/144p/index.m3u8` ونحوها حسب الجودات المختارة.

## نشر Railway
1. Deploy from GitHub أو Dockerfile.
2. اربط Volume على `/data`.
3. تظهر شاشة تسجيل دخول عند فتح اللوحة، ولا تعرض الواجهة أي كلمة مرور افتراضية.
4. اجعل HTTP target port هو `8080`.

## ملاحظات تقنية
- الجودات المحددة هي دقات إخراج مُرمّزة؛ اختيار دقة أعلى من المصدر لا يضيف تفاصيل غير موجودة، بل يرفع الدقة اصطناعياً.
- كل جودة إضافية تزيد حمل CPU وعرض النطاق والتخزين. إضافة العلامة المائية النصية تتطلب إعادة ترميز الفيديو. لتقليل الحمل اختر عدد جودات أقل و25 FPS وUltrafast وملف Economy.
- إذا حددت RTMP(S)، يستخدم FFmpeg tee لتوزيع نفس الترميز إلى HLS والوجهة الاختيارية. تحقق من سجل القناة إذا رفضت الوجهة الخارجية الاتصال.
- عداد المشاهدين هو عدد عناوين IP النشطة التي طلبت HLS خلال نافذة زمنية، وليس عدداً مؤكداً للأشخاص.
- لم يتم إجراء اختبار بث فعلي على Railway؛ اختبر المصدر والموارد قبل الإنتاج.
- لا يدعم التطبيق فك DRM أو تجاوز الحماية.


## Low bitrate profiles (v1.3.1)
Added 144p (256x144) and 240p (426x240) renditions for low-bandwidth connections. They are selectable per channel and included in the ABR master playlist.


## العلامة المائية النصية
- نص عربي/إنجليزي باستخدام خط Zain (Regular/Bold).
- إعدادات موضع، حجم نسبي لارتفاع الفيديو، شفافية، لون، هامش، حد خارجي وظل.
- تُطبّق العلامة قبل تقسيم الفيديو، لذلك تظهر على كل الجودات في HLS وخرج RTMP.
- يتطلب التثبيت اتصالاً بالإنترنت لتنزيل ملفات خط Zain من مستودع Google Fonts.

## تسجيل الدخول
تظهر شاشة دخول مستقلة قبل تحميل لوحة الإدارة. كلمة المرور لا تظهر في الواجهة أو في مخرجات سكربت التثبيت، وتبقى في ذاكرة الصفحة فقط حتى إغلاقها أو تحديثها.


## v1.4.1 — Stream stability
- Automatic HTTP/HLS reconnect attempts with bounded retry delay and read timeout.
- Background watchdog restarts FFmpeg processes that exit unexpectedly, without deleting the existing HLS playlist on recovery.
- HLS temporary segment writes and program-date-time tags reduce the chance of clients reading incomplete segments.
- Safer defaults: 6-second segments and a 12-segment live window.
- Per-variant encoder thread budgeting to reduce CPU oversubscription when multiple qualities are enabled.
- Rotating FFmpeg logs and closing parent log descriptors to prevent unbounded file growth and descriptor leaks.
- Dashboard polling slowed to reduce UI/API refresh pressure.

- Threads are budgeted per output quality (automatic mode distributes available CPU cores across selected qualities; manual mode is capped at four threads per quality).


## v1.5 — Railway-aware resource control and RTMP output
- Detects actual container CPU quota and cpuset from cgroups instead of trusting host-visible CPU count.
- Detects cgroup memory usage/limit for container-accurate RAM reporting in the dashboard API.
- Budgets x264 encoder threads against the container CPU quota and the number of active output renditions.
- RTMP tee output now selects the highest configured video rendition and its corresponding audio stream; HLS ABR remains available in parallel.
- RTMP publishing uses low-buffer packet flushing and FLV metadata flags. RTMP is an output destination: provide a valid `rtmp://` or `rtmps://` ingest URL from your streaming provider/server.
- Manual Stop now terminates the FFmpeg process group, waits for process exit, then removes the entire channel HLS directory, including `.ts`, `.m3u8`, and temporary segment files. The watchdog is prevented from restarting a manually stopped channel.
- Start/Stop operations are serialized per channel to reduce races with the watchdog.

## Railway deployment notes
- Mount a Railway Volume at `/data` for channel configuration, logs, logos, and HLS output. The service currently assumes one active replica because channel state and HLS files are local to that volume; do not increase replicas for this single-instance architecture.
- Keep the service HTTP target port at `8080` and health check at `/health`.
- Railway allocates resources according to the workspace plan and configured per-replica limits. The application reads the container's actual cgroup limits; it cannot unlock resources or bandwidth that the Railway plan has not allocated.
- RTMP/HLS egress is billed as network egress. Monitor Railway usage and set workspace usage limits as needed.
