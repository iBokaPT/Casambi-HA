# Home Assistant integration for Casambi using Bluetooth

[![Discord](https://img.shields.io/discord/1186445089317326888)](https://discord.gg/jgZVugfx)

This is a Home Assistant integration for Casambi networks using Bluetooth. Since this is an unofficial implementation of the rather complex undocumented protocol used by the Casambi app there may be issues in networks configured differently to the one used to test this integration.
Please see the information below on how to report such issues.

A more mature HA integration for Casambi networks can be found under [https://github.com/hellqvio86/home_assistant_casambi](https://github.com/hellqvio86/home_assistant_casambi). This integration requires a network gateway to always connect the network to the Casambi cloud.

## Выбор объектов и диммируемые сцены

Эта локальная модификация основана на `casambi-bt-hass` 0.2.2 (коммит `46313b2`) и использует `casambi-bt` 0.3.2.

Откройте **Настройки → Устройства и службы → Casambi Bluetooth → Настроить** у подключённой сети. Выбор сохраняется отдельно для каждой сети. Для светильников и групп с вертикальным каналом отметка управляет также соответствующей сущностью `number`.

| Импортировать | Как светильник | Результат для этой сцены |
| --- | --- | --- |
| ☐ | Любое значение | Сущность отсутствует |
| ☑ | ☐ | Обычная сцена, действие `scene.turn_on` |
| ☑ | ☑ | Диммируемый светильник, действия `light.turn_on` и `light.turn_off` |

При первом запуске сохраняется прежний набор сущностей. Вновь обнаруженные светильники и сцены импортируются по умолчанию, у новых сцен «Как светильник» снято. Для новых групп действует выбор «Импортировать группы», сделанный при подключении сети. После добавления или удаления объектов в Casambi перезагрузите запись интеграции. Если библиотека работает с кэшем, изменения появятся после получения свежей конфигурации сети. Для временно исчезнувшего объекта сохраняются предпочтения и запись реестра, чтобы при возвращении того же ID восстановились его настройки. До возвращения в каталоге его прежняя сущность может отображаться как недоступная.

**При исключении объекта или смене домена** форма перечислит существующие записи реестра, которые будут удалены. Закрытие формы до подтверждения отменяет изменения. При смене типа обновите ссылки в автоматизациях, сценариях и панелях, включая действие и новый `entity_id`. Например, для переведённой сцены укажите `light.turn_on` с новым ID из реестра. HA может присвоить суффикс при совпадении имён. У остальных сущностей сохраняются их ID и пользовательские настройки.

### Что означает яркость сцены

Включение вызывает `switchToScene(scene, 255)`. Переданная в `light.turn_on` яркость задаёт относительный уровень сцены в диапазоне 0–255. Выключение передаёт `switchToScene(scene, 0)`. Библиотека кодирует адрес сцены и отправляет ей команду `SetLevel`. Это задаёт нулевой уровень для сцены. Восстановление предыдущего освещения или освобождение ручного управления потребовало бы отдельной команды.

В HA отображается последнее успешно отправленное значение с признаком `assumed_state`. После загрузки или переподключения состояние и яркость неизвестны до следующей команды из HA. Библиотека сообщает состояния отдельных устройств. Изменения яркости сцены в приложении или с настенной кнопки могут расходиться с показанием HA. Реализацию адресации и состав объекта сцены можно сверить по исходникам. [Команды Casambi](https://github.com/lkempf/casambi-bt/blob/ec23769/src/CasambiBt/_casambi.py) · [Модель Scene](https://github.com/lkempf/casambi-bt/blob/ec23769/src/CasambiBt/_unit.py)

### Установка поверх существующей интеграции и откат

1. Запишите текущие версии HA и интеграции. В **Настройки → Система → Резервные копии** создайте и скачайте резервную копию с конфигурацией Home Assistant. Сохраните ключ восстановления, если включено шифрование. Также скопируйте текущую папку `custom_components/casambi_bt` за пределы `custom_components`. Резервная копия HA нужна для восстановления персональных ID, реестра и автоматизаций.
2. Для ручной установки замените **только** каталог `custom_components/casambi_bt` в конфигурации HA одноимённым каталогом из этой ветки и перезапустите HA. Используйте существующую запись сети. При установке через HACS учитывайте, что обновление из исходного репозитория может перезаписать модификацию.
3. При первом запуске сверьте список сущностей и несколько используемых в автоматизациях ID с прежними. Для проверки диммирования выберите одну сцену, проверьте включение, промежуточную яркость и выключение на оборудовании.
4. Для отката **до изменения выбора** верните сохранённый каталог интеграции и перезапустите HA. Для точного отката **после применения настроек** восстановите резервную копию Home Assistant, сделанную на шаге 1, вместе с прежним кодом. В этом случае конфигурация и автоматизации также вернутся к моменту копирования.

## Network configuration

See [https://github.com/lkempf/casambi-bt#casambi-network-setup](https://github.com/lkempf/casambi-bt#casambi-network-setup) for the proper network configuration. If you get "Unexcpected error" or "Failed to connect" different network configurations are the most common cause. Due to the high complexity of the protocol I won't be able to support all configurations allthough I might try if the suggested config doesn't work and the fix isn't to complex.

## Installation

### Manual

Place the `casambi_bt` folder in the `custom_components` folder.

### HACS

Add this repository as custom repository in the HACS store (HACS -> integrations -> custom repositories):

1. Setup HACS https://hacs.xyz/
2. Select HACS from the left sidebar
3. Search for `Casambi **Bluetooth**` in the searchbar at the top and select it. If you can't find it you might have to add this repository as a custom repository.
4. Click the Download button at the bottom right
5. Restart Home Assistant

## Features

Functionality exposed to HA:
- Lights
- Light groups
- Scenes

Supported control types:
- Dimmer
- White
- Rgb
- OnOff
- Temperature (Only for units since there are some open problems for groups.)
- Vertical

Not supported yet:
- Switches
- Sensors
- Additional control types (e.g. temperature, ...)
- Networks with classic firmware

## Reporting issues

Before reporting issues make sure that you have the debug log enabled for all relevant components. This can be done by placing the following in `configuration.yaml` of your HA installation:

```yaml
logger:
  default: info
  logs:
    CasambiBt: debug
    custom_components.casambi_bt: debug
```

The log might contain sensitive information about the network (including your network password and the email address used for the network) so sanitize it first or mail it to the address on my github profile referencing your issue.

## Development

When developing you might also want to change [https://github.com/lkempf/casambi-bt](casambi-bt). To make this more convenient run
```
pip install -e PATH_TO_CASAMBI_BT_REPO
```
in the homeassistant venv and then start HA with
```
hass -c config --skip-pip-packages casambi-bt
```

If you are unsure what these terms mean you might want to have a look at [https://developers.home-assistant.io/docs/development_environment](https://developers.home-assistant.io/docs/development_environment) first.
