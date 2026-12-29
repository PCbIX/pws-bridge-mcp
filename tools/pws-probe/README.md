# PWS in-process bridge PoC

Нативный probe/bridge для Anycubic Photon Workshop 4.3.0 (Qt 6.10.2, x64).
Инжектируется в процесс PWS, поднимает named pipe и работает напрямую с его объектами и
invokable-методами — без скриншотов и кликов по координатам.

## Уже работает

- список загруженных модулей;
- дерево QObject от `QCoreApplication` и `QGuiApplication::topLevelWindows()`;
- QMetaObject: сигнатуры (типы аргументов/возврата, argc, flags, absolute index);
- вызовы в GUI-потоке PWS через временный subclass `GWLP_WNDPROC` +
  `SendMessageTimeoutW`; оригинальный WndProc восстанавливается;
- скалярные аргументы (`int`, `bool`, `float`, `double`) и возвраты
  `void/int/bool/указатель`;
- адресные вызовы и чтение метаданных произвольного QObject через `meta_addr`;
- `QString`/`QStringList`/`QVariant`, достаточные для `ImportFilesDialog.importModelFiles`;
- **загрузка файла самим мостом** и получение списка моделей на платформе.

Проверено:

```text
models before: count 0
importvar <...asymmetric.stl>: ok, callResult -1
models: count 1, [{id:1, address:..., class:ModelData}]
```

То есть `importModelFiles(QVariant(QStringList))` реально загружает STL через внутренний
API; `ModelListDataModel.getAllModels()`/`getAllModelsIds()` возвращают объекты стола.
`AppGlobal.loadModel(QStringList,bool)` в этом состоянии ответил, но модель не добавил —
рабочий вход менять на него пока нельзя без дополнительного изучения.

## Запуск

```powershell
python tools\pws-probe\probe.py --out tools\pws-probe\pws-probe-snapshot.json
```

Контроллер находит `AnycubicPhotonWorkshop.exe`, инжектирует `pws_probe.dll`, снимает
дерево/метаданные, отправляет `quit` и выгружает DLL. PWS остаётся запущен.
Для вызовов `call/*`, `models`, `importvar` нужна запущенная PWS.

## Сборка

```powershell
zig c++ -target x86_64-windows-gnu -shared -O2 -std=c++17 -o pws_probe.dll pws_probe.cpp -lkernel32 -luser32
```

Для сборки используйте Zig (`zig c++ ...`); системный MSVC не требуется.

## Pipe API

`\\.\pipe\pws_probe_<pid>`, команды строками, ответы JSON-строками:

| команда | результат |
|---|---|
| `ping` | pid |
| `modules` | загруженные модули |
| `tree` | QObject-лес: id/parent/depth/address/class |
| `meta <id>` | QMetaObject узла: methods/types/returnType/index, properties |
| `meta_addr <hex>` | то же по адресу QObject |
| `models` | модели на платформе: count, `{id,address,class}` |
| `loadmodel <path> [bool]` | вызов `AppGlobal.loadModel` (пока не подтверждён) |
| `importvar <path>` | рабочий импорт через `ImportFilesDialog.importModelFiles(QVariant)` |
| `call0 <id> <method>` | метод без аргументов |
| `call <id> <method> [args...]` | метод со скалярными аргументами |
| `qstring <text>`, `qlist <text>` | проверка ABI QString/QStringList |
| `hookid` | проверка GUI-потока |
| `vtables` | диагностика vtable-слотов |
| `quit` | остановить pipe-поток и восстановить WndProc |

## Найденные точки входа

- `AppGlobal`: 259 методов QMetaObject; `getmodelListDataModel/0`,
  `loadModel/2(QStringList,bool)`, `fixModelByIds/1(QList<int>)`,
  `layoutModelsAll/1`, `hollowModelWithFilter/1(const osg::HollowPara*)`,
  `supportModel/1(const osg::SupportPara*)`, `perforateModel/1(const PerforationParas*)`,
  `saveModel/2`, `setUISelect/1`, `setViewer/1`.
- `command_manager`: 54 метода; `command_punch_model/4`, `cmd...autosupport`,
  `command_delete_selected_model/0`, `undo/0`.
- `PhotonFrameBufferObject`: 87 собственных методов (offset 62), включая
  `home/0`, `fitModelView/0`, `selAllNodes/0`, `setOrthoProject/1(bool)`,
  `yawRotate/1(double)`, `getOperationNums/0`.
- `ModelListDataModel`: 50 методов и 15 свойств; `getAllModels/0 -> QList<ModelData*>`,
  `getAllModelsIds/0 -> QList<int>`, `getModelForId(int) -> ModelData*`,
  `getModelNameForId(int) -> QString`, `onSelectModelAll(bool)`.
- QML: `ImportFilesDialog.importModelFiles(QVariant)`, `FileMenu.importFiles/0`,
  `SlicedSettingPrinter.saveToDisk/0`, `SupportConfWindow`.

Важно: Qt собран с `QT_NO_DATA_RELOCATION`; родительский metaobject надо получать через
getter в `superdata` (прямой указатель равен null), иначе absolute index неверный и вызов
падает в Qt6Quick. Это исправлено и проверено.

## План переноса всех тулов

Ориентир — `dsh-solidcraft-helper/plugin/solidcraft_bridge.js`: MCP-клиент подключается к
живому desktop-приложению по control channel и вызывает структурированные операции
(`tools/list`, `tools/call`), а не снимает экран. Для PWS роль control channel играет этот
in-process мост, поверх которого нужно поднять MCP-сервер с теми же именами и аргументами,
что у старого `photon-workshop-mcp`.

Очередность:

1. scene tools: `pw_open`, `pw_clear_scene`, `pw_select`, `pw_status` (через
   `ModelListDataModel`/`ModelData`, без UIA);
2. `pw_orient` — переиспользовать `orient.py`; `pw_rotate`, `pw_repair` — через
   `fixModelByIds` и внутренние трансформации;
3. `pw_hollow`/Punch/`pw_support`/`pw_layout` — вызовы
   `hollowModelWithFilter`, `perforateModel`, `supportModel`, `layoutModels*` с
   параметрическими структурами;
4. `pw_slice`, `pw_save_slice`, `pw_check_slice` — внутренний запуск слайсера и проверка
   через UVtools;
5. `pw_printer`, `pw_resins`, `pw_resin`, `pw_print_settings`, `pw_env` — данные из
   профилей/объектов PWS; старые мышиные/скриншотные `pw_click`, `pw_keys`,
   `pw_screenshot` в новый сервер не переносим — это UI-автоматизация, а не API;
6. обёртка MCP-сервера и сквозные тесты каждого тула на PWS.

## Ограничения

- Дерево читается из pipe-потока; вызовы уже маршалятся в GUI-поток.
- Поддерживаются простые типы; `QList<osg::Node*>`, `PerforationParas`, `SupportPara`,
  `UiModelInfo`, `LoadedMeshesList*`, `ModelData`-поля и пр. ещё предстоит подключить.
- Адреса/индексы привязаны к процессу PWS и версии Qt; после перезапуска их надо получать
  заново. Обновление PWS может менять метаданные.
- Инжектированный код остаётся до `quit`/выгрузки/перезапуска; контроллер пытается
  выгрузить DLL.
