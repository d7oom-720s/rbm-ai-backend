# RPM AI — Backend (Automated Automotive News Archive)

نظام الجلب والأرشفة التلقائي لتطبيق **RPM AI** (يعمل تلقائيًا كل 3 ساعات عبر **GitHub Actions**).

## كيف يعمل؟
1. يقرأ أولًا **المصادر العربية الموثوقة** (`ArabGT`, `المربع نت`, `سعودي شفت`).
2. ثم يقرأ **المصادر الإنجليزية والتسريبات والمراجعات** (`Motor1`, `Carscoops`, `Autocar`, `Car and Driver`, `CarBuzz`).
3. إذا غطّى موقع عربي نفس الخبر (مثل `BRABUS` أو `G63`) خلال آخر 48 ساعة ← **يعرض العربي أولًا** ويرفق الرابط الإنجليزي كمصدر إضافي.
4. يستخرج **الصورة الحقيقية** من كل خبر (`RSS media` أو `og:image`).
5. يرسل فقط **الأخبار الجديدة** إلى **Gemini API** (نص قصير فقط — اقتصادي جدًا) للترجمة والملخص والتصنيف (`رسمي` / `تسريب` / `تعديل` / `مراجعة`).
6. يحفظ الأخبار في **أرشيف دائم لا يُحذف** داخل:
   - `archive/articles.json` (الأرشيف الكامل)
   - `archive/latest.json` (آخر 80 خبرًا للتحميل السريع)
   - `archive/meta.json` (إحصائيات وتوقيت آخر تحديث)
7. يطبّق أولويات الذوق التحريري من `editorial_profile.json` (الألماني، الفاخر والخارق، التعديلات، المزادات، السعودية والخليج، الصيني التقني).

## إضافة مفتاح Gemini API بأمان
1. افتح صفحة المستودع `d7oom-720s/rbm-ai-backend` في GitHub ← **Settings** ← **Secrets and variables** ← **Actions**.
2. اضغط **New repository secret**.
3. Name: `GEMINI_API_KEY`
4. Secret: الصق المفتاح من Google AI Studio ثم اضغط **Add secret**.
5. (اختياري لاحقًا) لإرسال الإشعارات الفورية والأرشفة في السحابة، أضف Secret باسم `FIREBASE_SERVICE_ACCOUNT_JSON`.

## التشغيل اليدوي للتجربة
من تبويب **Actions** ← **Update RPM AI News Archive** ← **Run workflow**.
