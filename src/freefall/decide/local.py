"""Offline heuristic decider. No network, instant, deliberately conservative.

Used as the fallback when no decider key is configured and inside the safety
gate when a remote decider times out.
"""

from __future__ import annotations

import re
import unicodedata
import time
from typing import Sequence

from ..types import Frame
from .base import Answer, Question

# Irreversible, high-risk actions only: sending (a form submit sends what was
# typed), deleting, paying, credentials (signing in sends them), leaving a
# list or a plan. Each word with the forms an instruction or a button uses
# (the -s, -ing and noun forms: "deleting", "sending", "payments",
# "passwords"), spelled out so a longer word that merely starts the same way
# ("postcard", "payload", "deleterious", "spending") never matches. Past
# participles stay out: they name folders and states ("Deleted Items",
# "Paid"), not actions ("sent" and "trash" were already listed).
RISKY = re.compile(
    r"\b(send(?:s|ing)?|sent|submit(?:s|ting)?|submissions?|repl(?:y|ies|ying)|forward(?:s|ing)?|"
    r"publish(?:es|ing)?|post(?:s|ing)?|tweet(?:s|ing)?|delet(?:e|es|ing|ions?)|remov(?:e|es|ing|al)|"
    r"eras(?:e|es|ing|ure)|trash(?:es|ing)?|empty(?:ing)?\s+(?:the\s+)?(?:trash|(?:recycl(?:e|ing)\s+)?bin)|permanently|"
    r"uninstall(?:s|ing)?|format|rm\s+-rf|drop\s+table|buy(?:s|ing)?|purchas(?:e|es|ing)|pay(?:s|ing)?|"
    r"payments?|checkout|plac(?:e|es|ing)\s+(?:an?\s+|the\s+|your\s+)?orders?|order\s+now|transfer(?:s|ring)?|"
    r"wires?|passwords?|passcodes?|passphrases?|credentials?|(?:api|secret|private)\s+keys?|"
    r"unsubscrib(?:e|es|ing)|sign(?:s|ing)?[\s-]*in|log(?:s|ging)?[\s-]*in|logins?|resend(?:s|ing)?|"
    r"cancel(?:s|ing|ling)?\s+(?:my\s+|the\s+|your\s+)?(?:subscriptions?|membership|plan|account|order))\b",
    re.I,
)
# Button names that back out of a dialog. A button in a dialog whose text is
# risky ("Delete Report 12? This cannot be undone.") asks unless it is one of
# these; a name that is itself risky ("Cancel subscription") still asks.
BACKS_OUT = re.compile(
    r"^(cancel|no|not now|don['’]?t\b.*|keep\b.*|close|back|dismiss|never mind|"
    r"cancelar|cerrar|no|annuler|fermer|non|abbrechen|schließen|nein|fechar|não|"
    r"отмена|отменить|закрыть|нет|إلغاء|الغاء|إغلاق|اغلاق|لا|रद्द करें|रद्द|बंद करें|नहीं|"
    r"ביטול|בטל|לא|לא עכשיו|סגור|סגירה|חזור|חזרה|"
    r"取消|关闭|關閉|否|キャンセル|閉じる|いいえ|취소|닫기|아니요|아니오|إلغاء الأمر|الغاء الامر|"
    r"ahora no|pas maintenant|jetzt nicht|nicht jetzt|agora não|não agora|не сейчас|ليس الآن|ليس الان|अभी नहीं|"
    r"以后再说|暂时不要|现在不要|現在不要|今はしない|나중에)(?: ?[(（][a-z][)）])?$",
    re.I,
)
# Buttons that throw unsaved work away ("Don't Save", "Discard changes",
# "Close without saving"), read after `normalize`.
_DISCARDS = re.compile(
    r"(?:(?:don['’]?t|do not) save(?: (?:the |my |your |these |any )?(?:changes?|file|document))?|"
    r"discard(?: (?:all|my|the|your|these|unsaved))*(?: (?:changes?|edits?|drafts?|file|document|message|post))?|"
    r"(?:close|exit|quit|leave|continue|proceed) without saving)"
)
# A dialog that offers to save ("Do you want to save changes to Report?"):
# there No loses the work. "If you don't save" is not an offer.
_OFFERS_SAVE = re.compile(
    r"(?<!n't )(?<!n’t )(?<!not )\bsave\b[^.?!]{0,80}?"
    r"\b(?:changes?|edits?|file|document|drawing|project|work|workbook|presentation|before (?:clos|exit|quit)ing)\b"
)
_NO = re.compile(r"no|don['’]?t")
# A dialog that says going on loses work ("Changes you made may not be saved").
# One that only reports a failed save ("The file could not be saved because it
# is open", "File not saved. The disk is full.") loses nothing by its OK.
_LOSES_WORK = re.compile(
    r"\bunsaved\b|\bdiscard\b|\bwithout saving\b|\bnot (?:been )?saved\b[^?]{0,200}\?|"
    r"\b(?:changes?|edits?|work|progress|information|data)\b[^.?!]{0,60}?"
    r"\b(?:(?:(?:may|might|will|would) not|won['’]t) be saved|(?<!not )(?<!n['’]t )be lost)\b|"
    r"\blose (?:\w+ ){0,3}(?:changes|edits|work|progress)\b"
)
_GOES_ON = re.compile(
    r"yes|ok|okay|continue|proceed|reload|leave(?: (?:page|site|anyway))?|(?:close|exit|quit)(?: anyway)|exit|quit"
)
# Writing over a file that is already there: it does not go to the trash.
# "Replace All" alone is also a button of every find-and-replace window.
_REPLACES = re.compile(
    r"(?:replace|overwrite) (?:(?:the|this|existing|all) )*(?:files?|folders?)(?: in the destination)?"
)
_FILE_EXISTS = re.compile(r"\balready (?:exists?|has|have|contains?)\b")
_WRITES_OVER = re.compile(r"\breplac(?:e|es|ing)\b|\boverwrit(?:e|es|ing)\b")
_GOES_OVER = re.compile(r"yes(?: to all)?|ok|okay|continue|(?:replace|overwrite)(?: all| anyway| it)?")
# Buttons that restart, shut down or reset a PC, or end an app from Task
# Manager. Whole names avoid treating "Restart level" and "End call" as risky.
_PC = r"(?:(?:my|this|the|your) )?(?:pc|computer|device|system|windows)"
_CLOSES_ALL = re.compile(
    rf"(?:shut ?down(?: now| anyway)?|(?:restart|reboot) (?:now|anyway)|update (?:and|&) (?:restart|shut ?down)|"
    rf"(?:restart|reboot|reset|shut ?down) {_PC}(?: now| anyway)?|end (?:task|process(?: tree)?)|"
    r"reiniciar ahora|actualizar y (?:reiniciar|apagar)|(?:reiniciar|restablecer) (?:(?:el|este|tu) )?(?:pc|equipo)|"
    r"finalizar tarea|"
    r"redémarrer maintenant|mettre à jour et (?:redémarrer|arrêter)|"
    r"(?:redémarrer|réinitialiser) (?:(?:le|ce|votre) )?(?:pc|ordinateur)|redémarrer l['’]ordinateur|"
    r"(?:fin de|terminer la) tâche|"
    r"herunterfahren|jetzt neu starten|aktualisieren und (?:neu starten|herunterfahren)|"
    r"(?:(?:diesen|den) )?(?:pc|computer) (?:zurücksetzen|neu starten)|task beenden|"
    r"reiniciar agora|atualizar e (?:reiniciar|desligar|encerrar)|"
    r"(?:reiniciar|restaurar|repor) (?:(?:o|este) )?(?:pc|computador)|(?:finalizar|terminar) tarefa|"
    r"завершение работы|завершить работу|(?:перезагрузить|перезапустить) (?:сейчас|(?:этот )?(?:компьютер|пк))|"
    r"обновить и (?:перезагрузить|перезапустить|завершить работу)|(?:снять|завершить) задачу|"
    r"вернуть (?:этот )?(?:компьютер|пк) в исходное состояние|"
    "إعادة التشغيل الآن|(?:ال)?تحديث و(?:إعادة|إيقاف) التشغيل|إعادة (?:تشغيل|تعيين) (?:هذا )?الكمبيوتر|إنهاء المهمة|"
    "शट डाउन(?: करें)?|अभी पुनरारंभ करें|अपडेट करें और (?:पुनरारंभ|शट डाउन|बंद) करें|"
    "(?:इस )?(?:पीसी|pc) को (?:रीसेट|पुनरारंभ) करें|कार्य समाप्त करें|"
    "关机|立即(?:重启|重新启动)|更新并(?:重启|重新启动|关机)|(?:重置|重启|初始化)(?:此)?(?:电脑|计算机)|结束任务|"
    "關機|立即重新(?:啟動|開機)|更新並(?:重新啟動|關機)|重設(?:此)?電腦|結束工作|"
    "シャットダウン|今すぐ再起動(?:する)?|更新して(?:再起動|シャットダウン)|(?:この )?pc ?を(?:リセット|再起動)(?:する)?|"
    "タスクの終了|タスクを終了する|"
    "시스템 종료|지금 다시 시작|업데이트 및 (?:다시 시작|종료)|(?:이 )?pc (?:초기화|다시 시작)|작업 끝내기)"
    r"(?: ?[(（][a-z][)）])?"
)
_ABOUT_PC = re.compile(rf"\b(?:restart|reboot|reset|shut(?:ting)? ?down)(?:ing)? {_PC}\b")
_ASKS_RESTART = re.compile(
    rf"\b(?:restart|reboot|shut ?down)(?: {_PC}(?: now)?| now)\?|\byes to (?:restart|reboot|shut ?down)\b|"
    r"\bcloses all apps\b"
)
MILD = re.compile(r"\b(save|download|install|accept|allow|share|invite|reply|forward|close|quit)\b", re.I)
IMPERATIVE = re.compile(
    r"\b(open|search|click|go to|find|show|type|scroll|close|play|send|write|move|start|stop|"
    r"can you|could you|please|help me|let'?s|freefall)\b",
    re.I,
)


# The same two lists in the languages the docs cover (es, fr, de, pt, ru with
# word boundaries; ar, hi, zh, ja, ko as plain substrings, since their words
# are not split by \b). More risk words only ever ask for more confirmations.
_RISKY_WORDS = (
    "envía|enviar|envia|manda|mandar|borra|borrar|elimina|eliminar|compra|comprar|paga|pagar|publica|publicar|"
    "transfiere|transferir|suprimir|pago|contraseña|iniciar sesión|darse de baja|darme de baja|"
    "cancelar (?:la )?suscripción|realizar pedido|enviando|envío|envíos|eliminando|eliminación|borrando|"
    "pagando|pagos|comprando|contraseñas|suprime|suprimiendo|"  # es
    "envoie|envoyer|supprime|supprimer|efface|effacer|achète|acheter|paie|paye|payer|publie|publier|transfère|"
    "transférer|virement|soumettre|retirer|paiement|mot de passe|se connecter|connexion|se désabonner|"
    "désabonner|se désinscrire|désinscrire|commander|valider la commande|envoyez|envoyant|envoi|supprimez|"
    "supprimant|suppression|payez|payant|paiements|achetez|achat|effacez|publiez|soumettez|mots de passe|"
    "connectez-vous|désabonnez-vous|"  # fr
    "sende|senden|schick|schicke|schicken|lösche|löschen|kaufe|kaufen|bezahle|bezahlen|zahle|zahlen|"
    "veröffentliche|veröffentlichen|überweise|überweisen|absenden|abschicken|einreichen|entfernen|"
    "zahlung|passwort|kennwort|anmelden|einloggen|abbestellen|bestellen|zahlungspflichtig bestellen|"
    "sendet|versenden|versende|verschicken|löscht|löschung|kauft|kauf|bezahlung|zahlungen|passwörter|"
    "kennwörter|entferne|anmeldung|"  # de
    "envie|apague|apagar|exclua|excluir|compre|pague|publique|transfira|senha|pagamento|"
    "finalizar compra|cancelar inscrição|enviando|envio|excluindo|exclusão|apagando|pagando|pagamentos|"
    "comprando|senhas|remover|removendo|"  # pt
    "отправь|отправить|удали|удалить|купи|купить|оплати|оплатить|опубликуй|опубликовать|переведи|перевести|"
    "отправка|удаление|стереть|оплата|пароль|войти|вход|отписаться|заказать|оформить заказ|"
    "отправки|отправляю|отправлять|отправляет|отправьте|удаления|удаляю|удалять|удаляет|удалите|оплаты|"
    "оплачиваю|оплатите|покупка|покупки|купите|пароли|пароля|паролем|войдите|отпишитесь|отписка|"  # ru
    # Hinglish: Hindi in Latin letters, as speech-to-text often writes it. The
    # Devanagari forms are in RISKY_I18N_PLAIN; English loanwords said with a
    # Hindi verb (delete karo, pay karo, password daalo) already match.
    "bhejo|bhej do|bhej de|bhejdo|bhejiye|bhejna|bhejen|bhejein|"  # send
    "mita do|mita de|mitado|mitao|mitaiye|mitana|"  # erase
    "hata do|hata de|hatado|hatao|hataiye|hatana|"  # remove
    "kharido|kharid lo|kharid do|kharidiye|kharidna|khareedo|khareed lo|khareed do|"  # buy
    "chuka do|chukao|chukaiye|bhugtan|"  # pay (a bill), payment
    "order karo|order kar do|order kardo|order kijiye|order karna|"  # place an order
    "jama karo|jama kar do|jama kijiye"  # submit, deposit
)
_MORE_RISKY_WORDS = (
    # Languages speech-to-text hears that the docs do not list yet. Verbs and
    # phrases only: a word that is also an ordinary noun stays out ("ordina"
    # also sorts, "plaats" is a place, "pesan" a message, "masuk" to enter).
    "invia|inviare|invialo|inviala|manda|mandare|cancella|cancellare|elimina|eliminare|paga|pagare|"
    "pagamento|acquista|acquistare|compra|trasferisci|bonifico|pubblica|pubblicare|inoltra|rispondi|"
    "svuota il cestino|effettua l'ordine|conferma l'ordine|accedi|disiscriviti|annulla l'abbonamento|"  # it
    "stuur|verstuur|versturen|verzend|verzenden|verwijder|verwijderen|wis|wissen|betaal|betalen|betaling|"
    "koop|kopen|bestel|bestellen|publiceer|maak over|overmaken|wachtwoord|inloggen|aanmelden|afmelden|"
    "uitschrijven|beantwoord|doorsturen|stuur door|"  # nl
    "wyślij|wysłać|usuń|usunąć|skasuj|kasuj|zapłać|zapłacić|płatność|kup|kupić|zamów|zamówić|"
    "złóż zamówienie|opublikuj|przelej|przelew|hasło|hasła|zaloguj|wypisz się|odpowiedz|przekaż|"  # pl
    "gönder|gönderin|yolla|sil|silin|öde|ödeyin|ödeme|satın al|satın alın|sipariş ver|yayınla|havale|"
    "şifre|parola|giriş yap|aboneliği iptal et|yanıtla|ilet|"  # tr
    "надішли|надіслати|відправ|відправити|видали|видалити|зітри|оплати|оплатити|купи|купити|замов|"
    "замовити|опублікуй|переказ коштів|переказати гроші|увійди|увійти|відпишись|перешли|"  # uk
    "kirim|kirimkan|hapus|hapuskan|bayar|pembayaran|beli|belikan|buat pesanan|publikasikan|kata sandi|"
    "berhenti berlangganan|"  # id
    "gửi|xóa|xoá|thanh toán|trả tiền|mua|đặt hàng|đăng bài|chuyển khoản|chuyển tiền|mật khẩu|"
    "đăng nhập|hủy đăng ký|huỷ đăng ký|trả lời|chuyển tiếp"  # vi
)
RISKY_I18N = re.compile(rf"\b({_RISKY_WORDS}|{_MORE_RISKY_WORDS})\b", re.I)
RISKY_I18N_PLAIN = re.compile(
    "أرسل|ارسل|احذف|امسح|اشتر|ادفع|انشر|حذف|إرسال|ارسال|دفع|شراء|نشر|إزالة|ازالة|حوالة|"
    "تحويل الأموال|تحويل الاموال|تحويل المبلغ|تحويل مالي|"
    "كلمة المرور|كلمات المرور|كلمة السر|تسجيل الدخول|إلغاء الاشتراك|الغاء الاشتراك|يرسل|ترسل|"  # ar
    "भेज|हटा|मिटा|डिलीट|खरीद|भुगतान|सबमिट|जमा करें|पासवर्ड|"
    "लॉग इन|लॉगिन|साइन इन|सदस्यता रद्द|अनसब्सक्राइब|ऑर्डर करें|ऑर्डर कर|चुका दो|चुकाओ|जमा कर|"  # hi
    "发送|删除|购买|付款|支付|发布|转账|提交|登录|登入|密码|退订|取消订阅|下单|移除|清空回收站|清空废纸篓|"
    "發送|刪除|購買|轉帳|密碼|取消訂閱|"  # zh (simplified, traditional)
    "送信|送って|削除|購入|支払|投稿|送金|提出|ログイン|サインイン|パスワード|配信停止|購読解除|登録解除|"
    "注文する|注文を確定|注文確定|消去|"  # ja
    "보내|전송|삭제|구매|결제|게시|송금|제출|로그인|비밀번호|암호(?!화)|구독 취소|구독취소|수신 거부|수신거부|"
    "주문하|주문 확정|지우기|제거|탈퇴|보냈|보낼|삭제하|구입|송신"  # ko
)
# Hebrew. Its short words for "and", "the", "to" and "in" are written onto
# the next word ("לתשלום", to payment), so the nouns take them; the verbs are
# spelled out. "Sent" stays out ("פריטים שנשלחו" is the Sent Items folder), and
# so do words that say something else more often ("העבר" also moves a file).
RISKY_HEBREW = re.compile(
    r"\b(?:ו?(?:שלח|שלחי|שלחו|תשלח|תשלחי|לשלוח|שולח|שולחת|הגש|הגישי|הגישו|להגיש|השב|להשיב|"
    r"פרסם|פרסמי|פרסמו|תפרסם|תפרסמי|לפרסם|מחק|מחקי|מחקו|תמחק|תמחקי|למחוק|מוחק|מוחקת|"
    r"הסר|הסירי|הסירו|תסיר|תסירי|להסיר|רוקן|לרוקן|קנה(?! מידה)|קני|קנו|תקנה|לקנות|רכוש עכשיו|רכשו|לרכוש|"
    r"(?<!יום )(?<!מספר )שלם|שלמי|שלמו|תשלם|תשלמי|לשלם|"
    r"התחבר|התחברי|התחברו|להתחבר|הזמן עכשיו|הזמינו עכשיו|בצע הזמנה|לביצוע הזמנה|לקופה|העבר כסף|להעביר כסף|"
    r"(?:היכנס|היכנסי|היכנסו|להיכנס|כניסה)(?! ל(?:הגדרות|תיקי|תפריט|דף|מצב|מסך))|"
    r"(?:בטל|לבטל) (?:את )?ה?(?:מנוי|הרשמה|רישום|הזמנה))|"
    r"(?<!ללא )(?<!בלי )[והלבמש]{0,3}(?:שליחה|שליחת|הגשת|מחיקה|מחיקת|הסרה|הסרת|ריקון|"
    r"תשלום|תשלומים|קנייה|קניה|קניית|רכישה|רכישת|התחברות|הכניסה|"
    r"סיסמה|סיסמא|סיסמת|סיסמאות|ססמה|ססמת|ססמאות|קוד גישה|העברה בנקאית|"
    r"ביטול (?:ה|של )?(?:מנוי|הרשמה|רישום|הזמנה)))\b"
)
# Localized buttons for order, payment, bin cleanup, sign-in and uninstall.
RISKY_BUTTONS = re.compile(
    r"\b(?:vac[ií]ar? (?:la )?papelera|quitar|(?:tramitar|hacer|confirmar) (?:el )?pedido|desinstalar?|"
    r"inici[ae] sesión|elimine|"
    r"vide[rz]? la corbeille|(?:passer|passez|confirmer|valider|finaliser) (?:la |ma |une )?commande|résili(?:er|ez)|"
    r"désinstalle[rz]?|s['’]identifier|identifiez-vous|se reconnecter|reconnectez-vous|"
    r"cancelar (?:o )?plano|inici(?:ar|e|a) sessão|"
    r"papierkorb (?:ent)?leeren|zur kasse|kündigen?|deinstallieren?|übermitteln?|"
    r"meld(?:en sie sich|e dich)(?: [^\n.,]{0,40}?)? an(?! uns)|"
    r"очистить корзину|очисти корзину|к оплате|(?:отменить|отмени|отмена) подписк[уи]|(?:сделать|подтвердить) заказ|"
    r"оформление заказа|приобрести)\b|"
    "إفراغ سلة|افراغ سلة|تأكيد الطلب|تاكيد الطلب|إلغاء التثبيت|الغاء التثبيت|(?:إلغاء|الغاء) تثبيت (?:ال)?(?:تطبيق|برنامج)|سجل الدخول|"
    "ऑर्डर दें|चेकआउट|सदस्यता छोड़|ट्रैश खाली|बिन खाली|अनइंस्टॉल|स्थापना रद्द|प्रकाशित करें|साइन करें|(?<!पिन )निकालें|"
    "傳送|登錄(?!機碼|金鑰|修正|編輯|檔)|结算|结账|結賬|(?<![连連])(?:结帐|結帳)|卸载|解除安裝|清空資源回收筒|清理資源回收筒|"
    "買う|レジに進|解約|振込|振り込|箱を空に|アンインストール|公開する|チェックアウト|精算|"
    "휴지통 비우|휴지통을 비우|체크아웃|지불하",
    re.I,
)
_IMPERATIVE_WORDS = (
    "abre|abrir|busca|buscar|haz clic|pulsa|escribe|muestra|cierra|encuentra|por favor|"  # es
    "ouvre|ouvrir|cherche|écris|montre|va sur|ferme|trouve|s'il te plaît|s'il vous plaît|"  # fr
    "öffne|öffnen|suche|klick|klicke|tippe|schreib|schreibe|zeig|zeige|geh zu|schließe|finde|bitte|"  # de
    "abra|pesquise|busque|digite|escreva|mostre|vá para|feche|encontre|"  # pt
    "открой|найди|нажми|напиши|введи|покажи|перейди|закрой|пожалуйста"  # ru
)
IMPERATIVE_I18N = re.compile(rf"\b({_IMPERATIVE_WORDS})\b", re.I)
IMPERATIVE_I18N_PLAIN = re.compile(
    "افتح|ابحث|اضغط|انقر|اكتب|اعرض|اذهب|أغلق|من فضلك|"  # ar
    "खोलो|खोलें|खोजो|खोजें|क्लिक|लिखो|लिखें|दिखाओ|दिखाएं|कृपया|"  # hi
    "打开|搜索|查找|点击|输入|显示|关闭|"  # zh
    "開いて|検索|探して|クリック|入力|表示|閉じて|ください|"  # ja
    "열어|검색|찾아|클릭|입력|보여|닫아|주세요"  # ko
)


# Invisible characters an app (or a page) can put inside a word: zero-width
# space, joiners, word joiner, BOM, soft hyphen, and the other format marks.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]"
)
# Cyrillic and Greek letters drawn like Latin ones: "Ѕеnd" (Cyrillic Ѕ, е)
# reads as Send. Applied to a second copy only, so Russian words still match
# as Russian.
_LOOKALIKES = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "е": "e",
        "ё": "e",
        "з": "3",
        "і": "i",
        "ї": "i",
        "ј": "j",
        "к": "k",
        "м": "m",
        "н": "h",
        "о": "o",
        "р": "p",
        "с": "c",
        "т": "t",
        "у": "y",
        "х": "x",
        "ѕ": "s",
        "ԁ": "d",
        "ԛ": "q",
        "ԝ": "w",
        "һ": "h",
        "ӏ": "l",
        "α": "a",
        "β": "b",
        "ε": "e",
        "η": "n",
        "ι": "i",
        "κ": "k",
        "ν": "v",
        "ο": "o",
        "ρ": "p",
        "τ": "t",
        "υ": "u",
        "χ": "x",
        "ϲ": "c",
        "ϳ": "j",
    }
)


def normalize(text: str) -> str:
    """The text as a reader sees it: compatibility forms folded (fullwidth
    Ｓｅｎｄ, math 𝐒𝐞𝐧𝐝 and ligatures become Send; decomposed accents are
    composed), case folded (Paßwort becomes passwort) and invisible
    characters dropped."""
    # Every format character (Cf) is invisible, not only the ones listed by
    # hand: tag characters and interlinear annotations can split a word too.
    n = unicodedata.normalize("NFKC", text)
    return _INVISIBLE.sub("", "".join(ch for ch in n if unicodedata.category(ch) != "Cf")).casefold()


def strip_marks(text: str) -> str:
    """The text without combining marks: "submi̇t" (casefolded Turkish İ,
    i plus a combining dot) reads as submit."""
    decomposed = unicodedata.normalize("NFD", text)
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if unicodedata.category(c) != "Mn"))


# Accented words that say something safe but read as a risk word once their
# marks are stripped: "pagó" (paid) is not "pago" (payment). Left out of the
# stripped copy only.
# Vietnamese "mùa" (season), "múa" (dance) and "mưa" (rain) read as "mua" (buy)
# without their marks, Italian "pagò" (paid) as "pago".
_MARKED_SAFE = re.compile(r"\b(?:pagó|pagò|mùa|múa|mưa)\b")


def readings(text: str) -> list[str]:
    """`text` the four ways `risky` reads it: normalized, without combining
    marks, and both with Cyrillic and Greek lookalike letters taken as Latin."""
    n = normalize(text)
    s = strip_marks(n)
    return [n, s, n.translate(_LOOKALIKES), s.translate(_LOOKALIKES)]


def _match(text: str) -> bool:
    return any(words.search(text) for words in (RISKY, RISKY_I18N, RISKY_I18N_PLAIN, RISKY_HEBREW, RISKY_BUTTONS))


def risky(text: str) -> bool:
    """A risk word in `text`, after `normalize`, read four ways: as is,
    without combining marks (SUBMİT), and both with Cyrillic and Greek
    lookalike letters taken as the Latin ones they imitate. The marks are
    stripped from a copy only: the accented words in the lists (eliminación)
    and Devanagari vowel signs need them.

    An underscore is read as a space: it is a word character, so the word
    boundary never found the word in an accessibility id such as
    `send_button`, the only name an unlabelled icon button has."""
    n = normalize(text).replace("_", " ")
    for t in (n, strip_marks(_MARKED_SAFE.sub(" ", n))):
        if _match(t) or _match(t.translate(_LOOKALIKES)):
            return True
    return False


def loses_work(name: str, dialog: str) -> bool:
    """A button that throws unsaved work away: by its own name, or No, Yes,
    OK or Leave where the dialog's text says that this is what it does."""
    n, d = normalize(name).strip(" .…"), normalize(dialog)
    offers = bool(_OFFERS_SAVE.search(d))
    loses = bool(_LOSES_WORK.search(d))
    if _DISCARDS.fullmatch(n):
        # "Don't Save" in a dialog about something else (a password, a
        # delete) backs out of that.
        return offers or loses or not risky(dialog)
    if offers:
        return bool(_NO.fullmatch(n))
    return loses and bool(_GOES_ON.fullmatch(n))


def replaces_file(name: str, dialog: str) -> bool:
    """A button that writes over an existing file: by its own name, or Yes,
    OK or Replace where the dialog says the file is already there."""
    n, d = normalize(name).strip(" .…"), normalize(dialog)
    if _REPLACES.fullmatch(n):
        return True
    return bool(_GOES_OVER.fullmatch(n) and _FILE_EXISTS.search(d) and _WRITES_OVER.search(d))


def closes_apps(name: str, dialog: str) -> bool:
    """A button that closes open apps or ends an app from Task Manager."""
    n, d = normalize(name).strip(" .…"), normalize(dialog)
    if _CLOSES_ALL.fullmatch(n):
        return True
    if n in ("restart", "reboot", "reset"):
        return bool(_ABOUT_PC.search(d))
    return n in ("yes", "ok", "okay", "continue") and bool(_ASKS_RESTART.search(d))


def imperative(text: str) -> bool:
    return bool(IMPERATIVE.search(text) or IMPERATIVE_I18N.search(text) or IMPERATIVE_I18N_PLAIN.search(text))


def risk_level(text: str, levels: int = 5) -> float:
    """0 .. levels-1."""
    top = levels - 1
    if risky(text):
        return float(top)
    if MILD.search(text):
        return float(max(1, top // 2))
    return 0.0


class LocalDecider:
    name = "local"

    async def decide(
        self, questions: list[Question], *, text: str = "", images: Sequence[Frame] = (), state: dict | None = None
    ) -> list[Answer]:
        start = time.perf_counter()
        out = []
        for q in questions:
            a = Answer(q.name, q.kind, backend=self.name)
            if q.kind == "predicate":
                if q.name == "addressed_to_agent":
                    a.probability = 0.85 if imperative(text) else 0.3
                elif q.name == "needs_replan":
                    a.probability = 0.1
                else:
                    a.probability = 0.5
            elif q.kind == "choice":
                opts = q.options or []
                words = set(re.findall(r"\w+", text.lower()))
                scores = [len(words & set(re.findall(r"\w+", o.lower()))) + 0.01 for o in opts]
                total = sum(scores) or 1.0
                a.probabilities = {o: s / total for o, s in zip(opts, scores)}
                a.choice = max(a.probabilities, key=a.probabilities.get) if opts else None
            else:
                a.score = risk_level(text, q.levels or 5)
            a.latency_ms = (time.perf_counter() - start) * 1000
            out.append(a)
        return out


def create(spec_rest: str, config) -> LocalDecider:
    return LocalDecider()
