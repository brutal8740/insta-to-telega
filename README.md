# insta-to-telega

Бот In Plus: сообщения и комментарии из Instagram (inplus.mobile.uz) приходят в Telegram-бота @inplusinboxbot. Ответ реплаем в Telegram уходит обратно в Instagram.

## Как пользоваться
- **Директ** → приходит «💬 Директ от …». Реплай на него → ответ уходит в директ.
- **Комментарий** → приходит «🗨 Новый комментарий от …». Реплай → публичный ответ под комментарием.
- Реплай **«/dm текст»** на комментарий → личное сообщение автору комментария.
- После отправки бот пишет «✅ Отправлено» или «❌ Не отправлено» с текстом ошибки Instagram.
- `/id` — бот покажет chat_id.
- `/check` — проверка токена Instagram (сам токен не показывается).

## Токен
- **IGAA…** (вход через Instagram): бот сам ходит на graph.instagram.com, сам подписывает аккаунт на вебхуки и раз в 5 дней продлевает токен (хранит его в базе на Volume). Если вставить в Railway новый токен, бот возьмёт его.
- **EAA…** (вход через Facebook): graph.facebook.com, продлевать не нужно.

## Railway
- Start Command: `python bot.py`
- Networking → Generate Domain, порт 8080. Адрес `/` отвечает `alive`.
- Volume с путём `/data`, чтобы база не стиралась.
- Переменные — см. `.env.example`. Значения вписываются только в Railway → Variables.

## Meta (Webhooks)
- Callback URL: `https://<адрес Railway>/webhook`
- Verify token: значение `WEBHOOK_VERIFY_TOKEN`
- Поля: `messages`, `comments`

## Проверка у себя
```
python3 -m venv .venv && .venv/bin/pip install aiohttp
.venv/bin/python test_local.py
```
Тест запускает бота с заглушками Telegram и Meta (настоящие ключи не нужны).
