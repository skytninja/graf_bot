from pathlib import Path

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage, SendPhoto
from aiogram.types import FSInputFile


CARDS = Path(__file__).parent / 'cards'


def illustration(text):
    if 'Главное правило' in text:
        return 'rules'
    if 'Чертёжная' in text:
        return 'welcome'
    for key, pattern in (
        ('warning', ('не удалось', 'не добавлен', 'лимит', 'удалить', 'недоступ', 'слишком')),
        ('payment', ('чек', 'оплат', '₽', 'платные')),
        ('edit', ('правк',)),
        ('added', ('добавлено', 'принят', 'подтвержден')),
        ('draft', ('черновик', 'пришлите', 'отправля', 'тз', 'сначала')),
        ('order', ('заяв', '№')),
    ):
        if any(word in text.lower() for word in pattern):
            return key
    return 'status'


async def illustrated_messages(make_request, bot, method):
    if not isinstance(method, SendMessage) or len(method.text) > 1024:
        return await make_request(bot, method)
    path = CARDS / (illustration(method.text) + '.jpg')
    if path.is_file():
        photo = SendPhoto(chat_id=method.chat_id, photo=FSInputFile(path),
                          caption=method.text, parse_mode=method.parse_mode,
                          caption_entities=method.entities, reply_markup=method.reply_markup,
                          reply_parameters=method.reply_parameters,
                          message_thread_id=method.message_thread_id)
        try:
            return await make_request(bot, photo)
        except TelegramBadRequest:
            # Some chats allow text but not media.
            pass
    return await make_request(bot, method)
