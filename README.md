# 7CAST Professional Restreamer — Multi-quality HLS + Optional RTMP(S)

لوحة إعادة بث متعددة القنوات باستخدام FastAPI وFFmpeg.

## الميزات
- إدخال مصادر HLS/M3U8 وDASH/MPD وHTTP(S) وRTSP(S) وغيرها مما يدعمه FFmpeg.
- إنشاء Master Playlist متعدد الجودات (Adaptive Bitrate HLS) لكل قناة.
- اختيار أكثر من جودة: 360p و480p و720p و1080p و1440p.
- رابط M3U8 رئيسي واحد يضم الجودات ويترك للمشغل اختيار الجودة تلقائياً.
- إخراج RTMP أو RTMPS اختياري بالتزامن مع HLS.
- تعديل اسم القناة والمصدر والجودات وHeaders ووجهة RTMP من لوحة التحكم.
- شعار مائي ظاهر فوق الفيديو مع رابط مباشر لكل قناة أو شعار عام مرفوع من الجهاز.
- التحكم بموضع الشعار وحجمه وشفافيته؛ الوضع الافتراضي أسفل اليمين حتى لا يحجب الفيديو.
- إعدادات الترميز: Ultrafast/Superfast/Veryfast/Faster، عدد Threads، وFPS.
- ملفات معدل بت اقتصادي/متوازن/جودة أعلى لتقليل أو رفع استهلاك النطاق.
- إحصائيات CPU/RAM والشبكة والمشاهدين النشطين حسب IP لطلبات HLS.
- حفظ القنوات والشعار وملفات HLS والسجلات داخل `/data`.

## روابط HLS
- Master: `/hls/CHANNEL_ID/index.m3u8`
- Variants: `/hls/CHANNEL_ID/360p/index.m3u8` ونحوها حسب الجودات المختارة.

## نشر Railway
1. Deploy from GitHub أو Dockerfile.
2. اربط Volume على `/data`.
3. كلمة مرور الإدارة الثابتة: `11q2rrt4`.
4. اجعل HTTP target port هو `8080`.

## ملاحظات تقنية
- الجودات المحددة هي دقات إخراج مُرمّزة؛ اختيار دقة أعلى من المصدر لا يضيف تفاصيل غير موجودة، بل يرفع الدقة اصطناعياً.
- كل جودة إضافية تزيد حمل CPU وعرض النطاق والتخزين. إضافة الشعار تتطلب إعادة ترميز الفيديو. لتقليل الحمل اختر عدد جودات أقل و25 FPS وUltrafast وملف Economy.
- إذا حددت RTMP(S)، يستخدم FFmpeg tee لتوزيع نفس الترميز إلى HLS والوجهة الاختيارية. تحقق من سجل القناة إذا رفضت الوجهة الخارجية الاتصال.
- رابط الشعار المباشر يجب أن يكون صورة PNG أو JPG أو WEBP متاحة من الخادم عبر HTTP(S)، وبحجم لا يتجاوز 5MB. يتم تنزيل نسخة داخل `/data/logos` عند تشغيل القناة.
- عداد المشاهدين هو عدد عناوين IP النشطة التي طلبت HLS خلال نافذة زمنية، وليس عدداً مؤكداً للأشخاص.
- لم يتم إجراء اختبار بث فعلي على Railway؛ اختبر المصدر والموارد قبل الإنتاج.
- لا يدعم التطبيق فك DRM أو تجاوز الحماية.


## Low bitrate profiles (v1.3.1)
Added 144p (256x144) and 240p (426x240) renditions for low-bandwidth connections. They are selectable per channel and included in the ABR master playlist.


### Full-frame logo (v1.3.2)
When logo position is set to `full`, the logo is scaled to exactly 100% of the input video frame width and height and overlaid at (0, 0), with no margins. This intentionally stretches the logo to the video frame aspect ratio.
