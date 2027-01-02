# PWS bridge — журнал изменений

Текущая версия: **4.3.0-r02** (для PWS 4.3.0; краткий changelog — в корневом `CHANGELOG.md`).

Все даты по локальному времени Windows (Europe/Moscow), 2026-12-28/29.

## Раунд 115 — 2027-01-02 (CPU-лимит UVtools в pw_check_slice)

- Симптом: во время `pw_check_slice` один `UVtoolsCmd.exe` использовал
  ~10–17 логических ядер и 1.4–4.4 ГБ RAM на большом P1 Max `.pp1m`.
- Причина: CLI UVtools не имеет опции `--threads`; `print-issues` по умолчанию
  задействует весь пул .NET. Все шесть проверок запускались без ограничения.
- Решение: `pw_check_slice(..., cpu_cores=4)`; значение передаётся через
  `DOTNET_PROCESSOR_COUNT` дочернему UVtools для `print-properties` и
  `print-issues`. `cpu_cores=0` возвращает неограниченный режим UVtools.
  В результат добавлено поле `cpu_cores` (effective limit или `null`).
- Замер на `out/pws-audit-slice.pp1m` (260 слоёв, все 6 проверок):
  - без лимита: 2.87 с, 47.8 с CPU, ~16.6 ядра;
  - 8 ядер: 2.91 с, 16.5 с CPU; 4 ядра: 3.44 с, 10.5 с CPU;
  - 2 ядра: 4.16 с, 8.9 с CPU.
- End-to-end `uvcheck.check`: `cpu_cores=4` → WARN/3 issues/SHA unchanged,
  6.87 с против 5.4 с без лимита, результат идентичен. Unit-тесты uvcheck:
  `ALL PASS` (включая cpu-limit env).

## Раунд 114 — 2027-01-02 (облачный логин: Low integrity у venv MCP)

- Симптом: PWS, запущенный из `pws-bridge-mcp`, терял облачный вход
  (`SlicedSettingPrinter.isLogin=false`), хотя сеть и пароль в порядке.
- Причина: workspace имеет Low Mandatory Level, и созданный в нём
  `mcp-servers/pws-bridge-mcp/.venv` унаследовал Low. MCP-серверы работали
  на Low integrity, а запущенный ими `AnycubicPhotonWorkshop.exe` наследовал
  Low token и не мог нормально войти в облако.
- Исправление окружения: `icacls <venv> /setintegritylevel (OI)(CI)Medium /T`
  для всех 9549 объектов `.venv` (файлы и каталоги, 0 ошибок). После этого MCP-процессы получили
  integrity `S-1-16-8192` (Medium). Скрипт:
  `tools/pws-probe/fix-pws-bridge-integrity.ps1`.
- Исправление в `server.py`: `_ensure_pws()` запускает PWS с
  `cwd=os.path.dirname(PWS_EXE)`.
- Матрица проверок:
  - штатный `Start-Process` без probe → позднее probe → `isLogin=true`;
  - ранняя загрузка DLL без команд (25 с) → `isLogin=true`;
  - ранняя загрузка DLL + 20 циклов `models` во время старта → `isLogin=true`;
  - `Popen` из Low-.venv (cwd workspace или install) без ранних команд →
    PWS Low → `isLogin=false`;
  - `Popen` из Medium-.venv → PWS Medium → `isLogin=true`;
  - штатный `pw_launch` после перезапуска MCP → PWS44416 Medium → `isLogin=true`
    (проверено повторно позже, остаётся true).
- `cloud_Log`: `read account password fail!` и HTTP 200 на
  `portal/index/reason` встречались и при рабочем запуске; это не причина.
  Пароль/аккаунт не менялись.

## Раунд 113 — 2027-01-02 (дозакрыты замечания финального аудита)

- `_progress_state()` теперь возвращает `read_error` при сбое `qvisible`
  (вместо молчаливого `visible=false`). `wait_settled()` считает такое чтение
  занятым/неизвестным, поэтому transient-ошибка не засчитывается как «тихо».
- `state_changed` использует точные `index/count` только если они целые на
  обоих снимках. Если позиция пропала/недоступна на одном из снимков, она не
  считается изменением: fallback на текстово-флаговый срез. Это закрывает
  ложный success при сбое чтения позиции после no-op вызова.
- Offline-проверки: qvisible error → timed_out=true/success=false;
  одинаковые имена → true; no-op → false; position lost after no-op → false.
- Live-проверка после правок: undo index15→14, geo 197688/398486→197602/398310;
  redo 14→15, geo обратно; success/state_changed/all_steps_changed=true,
  timed_out=false. `read_error=None` на нормальном чтении progress.

## Раунд 112 — 2027-01-02 (точный QUndoStack::index для state_changed)

- Повторный аудит показал: сравнение только `undoText/redoText/canUndo/canRedo`
  даёт ложные отрицания на одноимённых Punch. Решено нативно:
  `_module_export_table` обобщён для `Qt6Gui.dll`; вызываются экспорты
  `QUndoStack::index()` и `QUndoStack::count()` через GUI-поток.
- `history()` теперь возвращает точные `index`/`count` для активного стека и
  каждого `QUndoStack`; live-проверка: index 15, count 16.
- `state_changed` шага = изменение `(index,count)` (с резервным сравнением
  текстов, если позиция недоступна). `all_steps_changed` требует изменения на
  каждом шаге; `success` требует `all_steps_changed`, `timed_out=false`,
  `error=null`.
- Timeout-путь теперь всё равно читает позицию и записывает
  `calls[-1].state_changed` до break. Ошибка шага попадает в `calls[]` как
  `{ok:false,error}`; предыдущие шаги сохраняются. NaN/inf timeout
  отклоняются до мутации. Ошибка чтения progress считается «занято», а не
  «тихо».
- Live raw `out/undo-tools-verification.json` перегенерирован: undo1 index
  15→14 (197602/398310), redo1 14→15 (197688/398486), undo2 15→13
  (197515/398132) с state_changed=true на обоих шагах, redo2 13→15
  (197688/398486) также оба шага; restored_one/restored_two=true.
- Offline-тесты: одинаковые имена команд → success=true при изменении index;
  no-op → success=false/state_changed=false; timeout → success=false при
  state_changed=true в calls[-1]; частичный сбой на шаге2 → performed=1,
  calls содержит успешный шаг и ошибочный шаг; NaN/inf отклонены до вызова.

## Раунд 111 — 2027-01-02 (уточнение семантики undo/redo по аудиту)

- Независимый аудит первой версии дал WARN. Исправлено:
  - `success` теперь требует `state_changed` (изменение среза стека), а не
    только числа вызовов; no-op метод больше не даёт ложный успех;
  - `calls[]` содержит `state_changed` для каждого шага;
  - ошибка `call_address` на шаге сохраняет уже выполненные шаги в
    структурированном ответе, а не теряет отчёт;
  - `steps` (целое ≥1) и `timeout_s` (>0) валидируются до мутации;
  - `timeout_s` ограничивает ожидание settled-состояния; результат содержит
    `timed_out`; успех требует `timed_out=false`;
  - settled = два подряд чтения progress с `visible=false`; прогресс-узел
    кэшируется;
  - ранние ответы (`steps<1`, пустой стек, нет command_manager) имеют ту же
    схему: calls, elapsed_s, state_changed, timed_out, exhausted;
  - чтение `bCanUndo/bCanRedo` command_manager защищено try/except;
  - адрес command_manager при многошаговом вызове обновляется из состояния
    каждого шага.
- Найден и исправлен баг часов при первом тесте: deadline использовал
  perf_counter, а сравнение time.time; теперь monotonic/perf_counter
  разведены.
- Live-верификация после исправлений: success=true, state_changed=true,
  timed_out=false; undo1 197602/398310, redo1 197688/398486; undo2
  197515/398132, redo2 197688/398486. Raw:
  `out/undo-tools-verification.json`. Offline-тесты подтвердили no-op→false,
  timeout→false, пустой стек→false без вызовов.

## Раунд 110 — 2027-01-02 (нативные pw_history / pw_undo / pw_redo)

- Добавлены MCP tools `pw_history`, `pw_undo`, `pw_redo`.
- `bridge.history()` читает нативный `command_manager`/`AppGlobal` и все
  `QUndoStack`: `canUndo/canRedo`, `undoText/redoText`, `undoLimit`, active
  stack. Ничего не меняет; оформлен как serialized read.
- `bridge.undo(steps=1, timeout_s=30)` / `redo(...)` проверяют `canUndo` /
  `canRedo` до каждого шага, вызывают `command_manager::undo()/redo()` на
  GUI-потоке и возвращают `before`/`after`, `performed_steps`, `calls`,
  `elapsed_s`. Пустой стек — явный `success=false` с ошибкой, без изменения
  сцены.
- Проверено на живом PWS 170648: `history()` 0.276 с; undo реально изменил
  геометрию Back (197 688/398 486 → 197 602/398 310), redo вернул её ровно
  (197 688/398 486). Два шага `undo(2)` → 197 515/398 132, затем `redo(2)`
  → снова 197 688/398 486.
- `steps=0` и пустой стек возвращают `success=false` без вызова PWS-команд.
  MCP tools используют `_batched_tool` (history) и `_serialized_tool`
  (undo/redo), каждый ответ содержит `pws_state`.

## Раунд 109 — 2027-01-02 (pw_slice больше не добавляет поддержки скрытно)

- `slice()` при появлении `SupportModelCheckWindow` вызывал `prompt.ok()`, то
  есть «сделать поддержки и только потом слайсить». Это был скрытый побочный
  эффект: пользователь просил только слайс, а PWS поднимал модель и добавлял
  авто-поддержки (например 1910 слоёв / 95.5 мм вместо 1810 / 90.5).
- Теперь вызывается отдельный нативный слот `directSlicing()` — кнопка
  «No, Direct Slicing». В ответе добавлено
  `"support_prompt_action": "direct_slicing"`. Поддержки создаются только
  явным вызовом `pw_support`.
- Проверка на живой сцене без поддержек (2 модели, PWS pid170648):
  `finished=true`, `support_prompt_handled=true`,
  `support_prompt_action=direct_slicing`, `model_changed=false`,
  `meshSupported=0` у обеих моделей. Сохранённый временный слайс проверили
  UVtools: `ModelLayersCount=1810`, `LayerCount=1810`, `ZMax=90.4913`,
  `LastLayer.PositionZ=90.501`; временный файл удалён.

## Раунд 108 — 2026-12-31 (исправления по независимому аудиту)

- Независимый read-only сабагент выявил ABBA-риск: `_batched_tool` брал
  request mutex до operation mutex, а mutating tools — наоборот.
  `_batched_tool` теперь берёт `operation_guard()` → `_request_batch()`, как и
  `_serialized_tool`. `pw_recovery`/`pw_open_scene` теперь тоже идут под
  operation guard.
- Конкурентный стресс в двух процессах (20×`pw_status` + 20×`pw_select('all')`
  одновременно) завершился exit 0 за 16.41 с без 30-секундного таймаута.
- `hollow()` больше не выгружает полный меш каждую секунду: geometry fallback
  не чаще раза в 3 с, основной сигнал — запись завершения в лога PWS.
- `layout()` при отсутствии кэшированного `GlobalProgressBar` ищет его не чаще
  раза в секунду.
- `dialogs()` может принять уже прочитанный `progress_state`;
  `_state_snapshot()` больше не читает прогресс дважды.
- Сырые финальные тайминги read-only tools: `out/tool-audit-timings.json`
  (13 инструментов, 0.291–0.485 с). Конкурентный тест:
  `out/tool-audit-concurrency.json`.

## Раунд 107 — 2026-12-31 (аудит всех MCP-инструментов)

- `_serialized_tool` теперь оборачивает в `_request_batch` весь вызов:
  `ensure_ready`, тело инструмента и `pws_state`-снимок. `_json()` также
  батчит state-snapshot для инструментов без serialized-обёртки.
- Read-only инструменты (`pw_models`, `pw_geometry`, `pw_status`, `pw_events`,
  `pw_env`, `pw_scan`, `pw_controls`, `pw_meta`, `pw_recovery`,
  `pw_open_scene`, `pw_launch`, `pw_print_settings`) получили `_batched_tool`.
  `_request_batch` теперь lazy: при отсутствии PWS не пытается подключиться до
  первого реального запроса, поэтому launch/open продолжают работать.
- Замеры до/после на живом PWS 172436:
  `pw_status` 15.966→0.437 с, `pw_models` 9.343→0.342,
  `pw_events` 16.150→0.493, `pw_env` 9.582→0.355,
  `pw_meta` 10.025→0.368, `pw_scan` 10.755→0.347,
  `pw_controls` 10.549→0.310, `pw_geometry` 12.1→0.392,
  `pw_print_settings` 1.194→0.363.
- `pw_hollow`: исправлено ложное `completion_verified` по строке
  `HandleTaskStarted ... TASK_HOLLOW_MESH`. Теперь ожидается только запись
  завершения (`HandleHollowMesh`/`HandleTaskCompleted`/`onModelHollowed`).
  Проверка на тестовой модели: 2.545 с, evidence
  `HandleHollowMesh ... 模型抽壳任务完成`, тестовая модель удалена.
- `pw_layout`: `_progress_state` вызывается с закэшированным
  `GlobalProgressBar` вместо повторного `find_node` каждые 0.3 с.
- Контрольные замеры после батчинга: `pw_open` 2.794 с (включая штатную
  паузу импорта), `pw_select` 0.401, `pw_export_stl` 0.398,
  `pw_support` 0.557, `pw_delete` 1.059. `pw_layout` 9.833 с — это время
  самой раскладки PWS и штатных пауз Placing panel, не переоткрытие pipe.

## Раунд 106 — 2026-12-31 (ускорение Punch: 74 с → 3.1 с)

- Причина задержки была не в worker’е PWS, а в bridge:
  - каждый `request()` заново открывал/закрывал named pipe (~0.18 с на
    маленький QObject/memory-запрос);
  - `_validate_surface_point` дважды гонял Python-цикл по ~396k треугольников;
  - `punch()` многократно выгружал весь меш через `geometry()`: после preview,
    каждую секунду ожидания и после завершения. Ожидание worker’а было
    в основном ожиданием этих выгрузок.
- `_serialized` теперь удерживает один probe-pipe на всю операцию
  (`_request_batch`); запросы внутри geometry/validation/punch переиспользуют
  соединение и общий request-mutex.
- `_model_geometry_data` векторизован на NumPy для вершин/индексов;
  `_validate_surface_point` переписан на NumPy для ближайшего треугольника и
  ray-thickness. Результат сверен с прежним Python-алгоритмом до 1e-6 мм.
- Из ожидания Punch убраны периодические выгрузки geometry; `onModelPerforated`
  — штатный сигнал завершения. После preview больше не выгружается `g0`.
  В ответ добавлен `timings` (`validate_s`, `setup_and_perforate_s`, `post_s`,
  `total_s`).
- Замер на живом PWS 172436, временная третья модель `asymmetric.stl`:
  полный `punch` **3.12 с**, `success=true`, `geometry_changed=true`,
  `onModelPerforated`; validate 0.503 с, setup+perforate 2.358 с,
  post 0.035 с. До оптимизации те же вызовы занимали ~74–84 с. Тестовая
  модель удалена, две рабочие модели не изменены.

## Раунд 105 — 2026-12-31 (bool-результат perforate и диагностика gate)

- `GizmoController::perforate()` возвращает `bool`, но probe отдаёт весь RAX
  как `ptr`. Раньше bridge считал истиной любой ненулевой указатель, включая
  мусорные старшие байты (`0x7fff…5200` при false). Теперь проверяется только
  младший байт (`ptr & 0xff`), в результат добавлено `perforate_started`.
  При false ожидание worker больше не выполняется впустую.
- Перед вызовом perforate в результат добавлен read-only снимок
  `perforate_gate_before`: `byte188`, `byte189`, `byte18a`, `byte18b`,
  `preview_ptr`. Штатная готовность: 188=1, 189=1, 18a=0, preview≠0.
- На восстановленном baseline `session-b5d turn 50` (обе детали после BCC
  Hollow) повторены все 8 Punch Back и 2 Punch Cover. Все 10 завершились
  `success=true`, `geometry_changed=true`, `onModelPerforated`, глубиной
  2.6 мм. Один промежуточный сбой `perforate_started=false` после серии
  операций воспроизведён; восстановление сохранённого `.pwscene` вернуло
  рабочее состояние. Автоматический сброс этого PWS-состояния не заявлен.

## Раунд 104 — 2026-12-31 (нативный фон без TOPMOST/UIA; проверка QML-параметров)

- Из `bridge.py` удалены `_set_pws_window_topmost` и все вызовы
  ShowWindow/SetWindowPos; UIA set_focus в штатном коде отсутствует. Punch
  использует только in-process render-pump. Проверено на PWS 57264: окно не
  foreground, `WS_EX_TOPMOST=false`, прямоугольник окна не меняется.
- `punch()` теперь сначала выбирает страницу Punch (`currentPage=1`,
  `updateType`), затем пишет D1/D2/L1/L2/keep, читает QML обратно, вызывает
  `setParas` и проверяет `PerforationParas` (`r1=d2/2, r2=d1/2, e1=l2,
  e2=l1, keep`). При расхождении BridgeError до preview. Причина: на неверной
  странице QML принимал лишь часть значений, PWS молча резал L2=1.0 или
  формировал несовместимые D1/D2, что давало `onPerforationError` и падение.
- Проверено: QML readback 3/2/2/2.6, PerforationParas 1.0/1.5/2.6/2.0,
  фактическая глубина 2.6 мм. Back — 8/8 Punch и ray-check 8/8; Cover — 2/2
  и 2/2; PWS 57264 жив. Полные данные — `out/pws-final-build.json`,
  `out/verify-final.txt`, `out/uvtools-*.txt`.
- UIA-фокус/нормализация окна сохранены только как архивный аварийный резерв
  (`out/archive-uia-tainted/`), в публичном MCP не используются.

## Раунд 103 — 2026-12-31 (render-pump Punch; исторический, UIA/TOPMOST удалены в раунде 104)

- `punch()` в рабочем `bridge.py`: render-pump `QQuickItem::update` +
  `QCoreApplication::processEvents` во время ожидания worker’а; поиск
  видимого окна PWS по PID. Этот промежуточный вариант ещё использовал
  `HWND_TOPMOST`/UIA-фокус; оба способа позднее признаны нарушением и удалены.
  `allow_deeper_than_wall=true` разрешает осознанный сквозной слив при
  L2 > локальной толщины; обычный guard `L2+0.05 мм` сохранён.
- `_closest_point_on_triangle` защищён от нулевых знаменателей; валидатор
  `_validate_surface_point` пропускает треугольники нулевой площади. Это
  устранило `ZeroDivisionError` после первого Punch Cover на BCC-меше.
- Публичный MCP `pw_punch` больше не принимает `use_appglobal`,
  `use_release_slot`, `use_window_click`, `use_left_release_raw`,
  `use_press_flag`. Низкоуровневые поля остаются только для диагностики, но
  не доступны через MCP. Рабочий маршрут — native preview/perforate.
- Первые артефакты того раунда сохранены в `out/archive-uia-tainted/` и не
  являются финальными; актуальный результат — раунд 104.

## Раунд 102 — 2026-12-30 (Repair-диалог: чинить, а не отменять)

- `ensure_ready()` при видимом `ModelRepairWindow` нажимает кнопку
  **Repair** («Исправить»/«Восстановить»), а не Cancel, и ждёт до 15 с
  закрытия диалога, после чего выполняет запрошенное MCP-действие.
- Цель: импортированные модели с ошибками автоматически чинятся PWS, а
  модальный статус не остаётся висеть.

## Раунд 101 — 2026-12-30 (автоматическое снятие зависших диалогов)

- Перед каждым изменяющим MCP-вызовом `_serialized_tool` вызывает
  `bridge.ensure_ready()`: закрывает видимый `FailedToAddHoleDialog` и
  `ModelRepairWindow` (нажимает Cancel через QML-сигнал), чтобы старый
  repair-диалог не оставался висеть и не блокировал следующие операции.
- Каждый успешный ответ MCP по-прежнему содержит `pws_state` с models,
  progress и dialogs (включая `repair_model`).

## Раунд 100 — 2026-12-30 (состояние PWS в каждом ответе MCP)

- `server._json` теперь добавляет к каждому успешному ответу MCP
  `pws_state`: running/pid/model_count/models, progress и dialogs.
- В `dialogs()` добавлено распознавание модального `ModelRepairWindow`
  (`repair_model.present/visible`, title `Repair Model(s)`), которое раньше
  не попадало в отчёт и из-за которого состояние PWS казалось нормальным.
- Добавлен MCP-инструмент `pw_export_stl(path, model_id)` для экспорта
  текущей живой геометрии PWS в бинарный STL.

## Раунд 99 — 2026-12-30 (причина падений Punch: модель ещё Evaluating)

- PWS после импорта сразу показывает модель в списке, но ещё находится в
  `Evaluating model...`; picker camera/geometry не готовы. Ранний Punch
  падал (`picker camera pointer unavailable`) или ронял PWS.
- `load_file` теперь ждёт 2 с после появления модели; `_ensure_pws` после
  свежего запуска PWS ждёт 4 с инициализации окна/viewport.
- `pw_punch` выбирает модель по id до чтения picker camera и до 10 с
  повторяет `_choose_model` при временной недоступности камеры.
- Проверено через MCP без ручных задержек: pw_launch → clear → open
  asymmetric.stl → pw_punch (`l2=1.0`, `keep=true`) →
  `success:true`, new_models `[asymmetric.stl_keep1]`, PWS жив, 2 модели.

## Раунд 98 — 2026-12-30 (закрытие оставшихся замечаний ревью)

- `pw_hollow`: progress bar больше не считается доказательством завершения;
  `completion_verified=true` только по `TASK_HOLLOW_MESH` или реальному
  изменению и стабилизации геометрии.
- `pw_punch`: успех требует положительного подтверждения — новой модели при
  `keep=True` либо изменения геометрии/лога при `keep=False`; native
  `perforate_result.ok` сам по себе не даёт success. `timeout_s` используется
  полностью (без ограничения 15 с), опрос модели/геометрии — не чаще раза в
  секунду.
- Весь MCP-вызов теперь удерживает operation-mutex: `pw_open`,
  `clear_scene/delete/select/layout/rotate/scale/mirror/repair/support`,
  `slice/screenshot/save_slice`, `orient/prepare/hollow/punch` обёрнуты
  `_serialized_tool` в server.py, поэтому составные операции атомарны между
  процессами.

## Раунд 97 — 2026-12-30 (Hollow ждёт завершения, Punch success)

- `pw_hollow` больше не возвращается через 4–5 секунд с «подожди»:
  после Apply/Update он читает геометрию выбранной модели и ждёт, пока
  vertex/triangle counts изменятся и стабилизируются (или появится
  TASK_HOLLOW_MESH). Возвращает `completion_verified=true` и
  `log_evidence="geometry_changed"`; таймаут 180 с.
- Проверено через MCP на Cover: `completion_verified=true`,
  `log_evidence="geometry_changed"`, поля BCC/Filter 0/Max Cavity 50
  прочитаны, геометрия 80 062 вершины / 158 884 треугольника.
- `_left_panel_manager` делает один запрос дерева вместо двух.
- `pw_punch`: `success` больше не зависит от отсутствующей строки лога —
  учитываются `perforate_result.ok/result`, новые модели (`keep=True`) и
  отсутствие error/dialog. На тестовой asymmetric.stl `keep=True` создал
  `asymmetric.stl_keep1`, но старый log-критерий давал success=false.
- `pw_punch` больше не опрашивает `model_list` каждые 0.3 с во время
  native perforation (только after 1.5 s, затем не чаще раза в секунду при
  keep=True); прогресс читается один раз после завершения.
- В `pw_env` добавлены `mainwindow_module`, `gizmo_controller`,
  `punch_preview_rva_readable` для диагностики.

## Раунд 96 — 2026-12-30 (полный аудит и ревью)

- `clear_scene` больше не использует одиночный `clearscene`, который оставлял
  последнюю модель: удаляет модели по одной через `delete_model`.
  Проверено: `pw_clear_scene` и `pw_prepare` проходят без timeout.
- Добавлен межпроцессный operation-mutex на всю высокоуровневую операцию
  (не только на отдельный pipe-RPC); инициализация named mutex защищена
  `threading.Lock`; `snapshot` освобождает pipe.
- `pw_punch`: нормаль нормализуется, проверяется совпадение с нормалью
  ближайшей грани, ray-проверка толщины fail-closed, при любой ошибке до
  `perforate` состояние GizmoController сбрасывается.
- `pw_hollow`: если запрошенные `filter_type`/`max_cavity_number`/spинбоксы
  не найдены или read-back не совпал, Apply не нажимается.
- `pw_slice`: `ClickSliceButton` — сигнал, а не invokable; эмитится напрямую
  на QmlSlice, fallback остаётся. Завершение дополнительно определяется по
  смене id модели; прогресс читается без повторного построения дерева.
- Полный read-only аудит через MCP: 14/14 вызовов прошли. Действия:
  select/rotate/scale/mirror/orient/repair/support/prepare/clear/delete/open/
  layout — прошли; slice/save/check/screenshot — прошли, но slice завершался
  дольше таймаута и определялся после доработки.

## Раунд 95 — 2026-12-30 (Layout: прямое состояние и ожидание)

- `QmlLayout.layoutAll()` — правильный прямой вызов; он запускает
  асинхронную задачу PWS. Виртуальные `clicked`-сигналы кнопки Layout All
  больше не используются.
- После `layoutAll` `pw_layout` читает состояние `GlobalProgressBar`
  (`_progress_state`): ждёт появления/исчезновения задачи, с 5-секундным
  grace-периодом, если задача завершилась быстрее первого опроса.
- Проверено на чистом PWS 4.3.0 (pid 105004) через MCP: две исходные модели
  разложены — Back X −135.598…+4.098, Cover X +5.859…+135.640, зазор
  1.761 мм, Y ±91.876.
- `progress_seen=false` возможен, если задача завершилась до первого опроса;
  итоговая проверка — `pw_geometry`, а не только флаг progress.

## Раунд 94 — 2026-12-30 (падение Punch и запас толщины)

- Повторный инцидент: на BCC-Cover (id0/id3) Punch в
  `(20.75, 70, 4.7668)` с `L2=1.5` уронил PWS; лог/дамп снова не дали
  записи. Валидатор видел локальную толщину 1.49 мм.
- Guard ужесточён: требуется `local_thickness >= L2 + 0.05 мм`. Тест через
  MCP: `L2=1.5` на BCC-Cover отклонён до preview, PWS жив, геометрия не
  изменилась.
- На тестовой BCC-Cover `L2=1.4` и `1.3` проходят guard, но PWS отвечает
  `Shell is too deep`; при `1.3` после этого меняется топология меша (3→2
  части), хотя отверстия нет. Это внутреннее поведение PWS на BCC-оболочке;
  мост не должен считать такой вызов успешным, а агенту необходимо
  проверять `success:true` и `pw_geometry`.
- Проверено, что новые `filter_type=0` и `max_cavity_number=50` реально
  читаются: `hollow_filterType 0→0`, `hollow_maxCavityNum 1.000000→50.000000`,
  `fields_after["Max Cavity Number"]="50,000000"`.

## Раунд 93 — 2026-12-30 (документация для агентов)

- Скилл `pws-bridge-mcp` дополнен: `filter_type=0` (Number) и
  `max_cavity_number=50` в сигнатуре и правилах, запрет случайного
  `lattice_structure=2`, read-back полей Hollow, `progress`/
  `completion_verified`, проверка локальной толщины стенки перед Punch и
  запрет обходить guard/повторять Punch после ошибки preview.
- `PWS-ACTION-REQUIREMENTS.md` дополнен теми же правилами.

## Раунд 92 — 2026-12-30 (Filter Type и Max Cavity Number)

- В `pw_hollow`/`bridge.hollow` добавлены параметры `filter_type` (по
  умолчанию 0 = Number) и `max_cavity_number` (по умолчанию 50).
- Значения выставляются через QML-свойства `hollow_filterType` /
  `hollow_maxCavityNum` и дублируются через спинбокс `Max Cavity Number`;
  результат содержит read-back `fields_after` и
  `hollow_filterType_before/after`, `hollow_maxCavityNum_before/after`.
- Схема MCP проверена: defaults `wall=None, accuracy=None, CS=10.0,
  SR=1.0, lattice_structure=0, filter_type=0, max_cavity_number=50`.

## Раунд 91 — 2026-12-30 (защита Punch от падения PWS)

- Инцидент: после первого Punch по hollow-Cover второй Punch в
  `(120.75, -70, 4.7668)` вернул `PWS did not create the Punch preview/PerfParas`,
  после чего процесс PWS 4.3.0 завершился; нового `.dmp` и события
  Application Error для этого запуска не появилось.
- `_validate_surface_point` теперь проверяет локальную толщину стенки:
  из точки вдоль `-normal` ищется первое пересечение с сеткой; если она
  меньше `L2` (допуск 0.05 мм), вызов отклоняется до native preview.
- При неудачном preview `GizmoController+0x188` сбрасывается в 0, чтобы не
  оставлять полувзведённый Punch для следующего вызова.
- Это не устраняет внутренний баг PWS в preview, но не даёт мосту передать
  туда заведомо неподходящую точку/глубину. Проверка выполняется по
  фактической геометрии перед каждым Punch.

## Раунд 90 — 2026-12-30 (защита дефолтов Hollow)

- В логе сессии `session-b5d338bc…` вызов шёл с явным
  `lattice_structure: 2`, поэтому PWS сделал пустую оболочку без BCC.
  Значения по умолчанию в схеме оставались 0/10.0/1.0; это проверено
  `tools/list`.
- В `pw_hollow` добавлено предупреждение в результате при явном
  `lattice_structure=2`: режим None отключает решётку, для BCC нужно опустить
  параметр или передать 0. Инструкция скилла `pws-bridge-mcp` усилена:
  не передавать 2 без прямого требования пользователя.
- `bridge.hollow` больше не ждёт 30 с строку лога, которая в новом процессе
  PWS может не сбрасываться: ожидание сокращено до 4 с, добавлены
  `progress`/`completion_verified`; вызывающий агент проверяет геометрию.

## Раунд 89 — 2026-12-30 (LeftPanelManager после свежего запуска)

- Симптом: на свежем PWS `find_node("LeftPanelManager")` не находил узел, и
  `pw_hollow` падал с `LeftPanelManager is not available`. Это не дочерний
  элемент QML-дерева: QML обращается к нему как
  `qmlViewManager.leftPanelManager` (QML-singleton QmlViewManager).
- `_left_panel_manager` теперь ищет `QmlViewManager` в дереве и читает
  свойство `leftPanelManager`; если singleton недоступен, `_switch_left_panel`
  не падает, а использует штатный QML-сигнал кнопки как fallback.
- `find_button` для кнопок левой панели (`Placing`, `Edit`, `Hollow/Punch`)
  проверяет только подписи внутри `CusHollowBtn`, а не все ~650 подписей.
- `pw_controls` теперь включает `QmlViewManager`/`LeftPanelManager` и
  производные `PlateDataModel`/`SupportProfileManager`, если они доступны.

## Раунд 88 — 2026-12-30 (несколько MCP-сессий на один PWS)

- Симптом: в другой сессии `pw_layout` возвращал
  `probe pipe not available` или висел, хотя новый код уже был загружен.
  Причина — несколько stdio MCP-процессов DSH и один экземпляр named pipe
  `pws_probe_<pid>`: один процесс держал соединение, остальные не могли
  подключиться.
- `PWSBridge.request()` теперь берёт межпроцессный именованный мьютекс
  `Local\pws_bridge_probe_request_v1` и закрывает pipe сразу после каждого
  запроса (с повтором подключения). Несколько MCP-сессий могут работать с
  одним PWS по очереди без взаимной блокировки.
- Проверено через MCP: два агента одновременно вызывали `pw_status`,
  `pw_geometry` и `pw_layout`; ошибок pipe/lock нет, `pw_layout` занял
  ~1.30 с внутри (3.9 с с обвязкой), обе модели на месте.

## Раунд 87 — 2026-12-30 (прямые вызовы вместо поиска кнопок)

- Причина минутного `pw_layout`: `find_button` перебирал ~650 подписей QML
  отдельными запросами через pipe, а PWS 4.3.0 содержит 12 525 QObject-узлов.
  `pw_layout` переведён на прямой `LayoutModelWindow.qmlLayout.layoutAll()`
  после `PlaceManager.currentPage=4`. Проверено через MCP на двух моделях:
  внутреннее время 1.36–1.38 с, оболочка вызова 3.7–3.8 с.
- Открытие левых панелей переведено на `LeftPanelManager`:
  `switchPlacingPage` (rotate/scale/layout), `switchEditPage` (delete),
  `switchHollowPage` (hollow/punch). При недоступности метода остаётся
  совместимый fallback через QML-сигнал кнопки.
- `pw_slice` пытается вызвать `QmlSlice.ClickSliceButton` напрямую; если
  сигнал недоступен через generic call, используется прежний путь `Slice Plate`.
- Проверено через MCP без изменения геометрии: `pw_layout` дважды, затем
  `pw_rotate(0,0,0)`; обе модели остались на месте (2 модели, bounds не
  изменились). `pw_rotate` открыл страницу Rotate напрямую.

## Раунд 86 — 2026-12-30 (чистка standalone-репозитория)

- Поддержанные модули `orient.py`, `printer_profile.py`, `resins.py`,
  `uvcheck.py` и `profiles/` перенесены из старого каталога
  `mcp-servers/photon-workshop-mcp/` внутрь `mcp-servers/pws-bridge-mcp/`.
  `server.py` импортирует их из собственного каталога; старый MCP-каталог
  удалён из публикуемого репозитория.
- Публичные README (`README.md`, `mcp-servers/pws-bridge-mcp/README.md`,
  `tools/pws-probe/README.md`) переведены на английский.
- Обновлены таблица состава репозитория и атрибуция MIT в корневом README.

## Раунд 85 — 2026-12-30 (BCC по умолчанию)

- Уточнён нативный enum `HollowPunchingWindow.latticeStructure`:
  `0=BCC` (по умолчанию), `1=FCC`, `2=None` (без решётки). Значение 0
  создаёт внутреннюю решётку, 2 — чистый двухслойный меш. UI-поле
  `fillType` — отдельное свойство панели (0=None, 1=BCC, 2=FCC).
- `pw_hollow`/`bridge.hollow` теперь по умолчанию используют BCC
  (`lattice_structure=0`), `cell_size_mm=10.0`, `structure_radius_mm=1.0`.
  Для явного отключения решётки нужно передать `lattice_structure=2`.
- Проверено: Punch работает и на BCC-модели со стенкой 1.5 мм
  (`d1=3, d2=2, l1=2, l2=1.5, keep=False`), не только на чистой оболочке.
  Документация обновлена: README, PWS-INTERNALS, PWS-ACTION-REQUIREMENTS.
- Исправлен разбор закрытого диалога `Failed to Add Hole`: ошибкой считается
  только фактически видимый QML-диалог (`qvisible`), после фиксации он
  закрывается через `close()`. Старые `title/description` больше не дают
  ложный отказ следующего Punch.

## Раунд 84 — 2026-12-29 (публикация)

- `server.py` теперь можно запускать как самостоятельный stdio MCP-сервер:
  добавлен `mcp.run(transport="stdio")`, имя сервера `pws-bridge-mcp`,
  путь к PWS можно переопределить переменной `PWS_EXE`.
- Для публикации подготовлен самостоятельный бандл: вместе с `pws-bridge-mcp`
  поставляются нужные support-модули (`orient`, `printer_profile`, `resins`,
  `uvcheck`), профиль принтера, `resin-shared/resin_uvtools.py`, probe
  (исходник и DLL), пример модели, `requirements.txt`, `LICENSE` и
  `run_server.cmd`. Локальные логи, кеши, PDB и snapshot-файлы с машинными
  путями в репозиторий не входят.

## Раунд 83 — 2026-12-29

**Punch на PWS-Hollow: причина и рабочий рецепт.**

- Найдено, что для Punch после собственного `pw_hollow` PWS 4.3.0 важны
  параметры Hollow и глубина Punch:
  - `pw_hollow(..., lattice_structure=2)` делает чистый двухслойный меш
    (в тесте 494 вершины / 980 треугольников, части 66+428); при
    `lattice_structure=0` (по умолчанию) появляется третья внутренняя
    часть/решётка (в тесте 1589 вершин).
  - `L2` должна соответствовать толщине стенки: для стенки 2 мм успешно
    `L2=2.0`; при `L2=5.0` PWS через ~31 с после `createShape` выдаёт
    `onPerforationError` и `startCrashReport`.
- В `pw_hollow` (bridge/server) добавлен параметр `lattice_structure`.
  Публичный путь проверен на свежем PWS:
  `pw_hollow(2.0, 1.0, 8.0, 2.0, lattice_structure=2)` →
  `pw_punch(-0.988533, 3.706999, 8.0, normal=(0,0,1),
  d1=4, d2=2, l1=2, l2=2.0)`.
  - `keep=True`: `success:true`, создана `asymmetric.stl_keep1`,
    `onModelPerforated`, без `onPerforationError`/`Failed to Add Hole`;
  - `keep=False`: `success:true`, новых моделей нет, исходный меш изменился
    494→554 вершины / 980→1104 треугольника, `onModelPerforated`, без ошибок.
- Ранее наблюдавшиеся падения PWS-Hollow → Punch объясняются неверными
  параметрами (infill + `L2=5` при стенке 2 мм), а не принципиальной
  невозможностью Punch на полой модели. Точка тоже должна быть подходящей:
  повторная точка `(-5.469415, 5.220806, 8.0)` на том же чистом Hollow
  не прошла; для новых точек использовать `pw_geometry` и проверять
  локальную геометрию.
- Документация обновлена: README, PWS-INTERNALS, PWS-ACTION-REQUIREMENTS
  больше не содержат старой оговорки «PWS-Hollow → Punch не подтверждён».

## Раунд 82 — 2026-12-29

**Punch-расширения, геометрия и сцена.**

- `pw_punch`: добавлены `model_id`, проверка точки по мешу выбранной модели
  (`surface distance <= 0.75 mm`, AABB + треугольники) и выбор целевой модели
  перед `enablePerforation`/`storePerfoationParas`. Сопоставление
  `model_id` ↔ `osg_model_transform` идёт по порядку списка моделей и BFS
  picker-камеры; на двух сплошных копиях `model_id=1` изменилась только
  модель 1 (модель 0 не изменилась).
- `keep=False` проверен на сплошной `asymmetric.stl`: `success:true`,
  новых моделей нет, исходный меш изменился 66→114 вершин / 128→224
  треугольника, лог `onModelPerforated` без ошибок.
- `pw_geometry`: чтение `osg_geometry` через `callptr`
  (`getVertexArray`, `getPrimitiveSetList`, `getMode`, `getNumIndices`,
  `getDataPointer`). Возвращает bounds, части,vertices/triangles и
  опциональные face normals; для solid `asymmetric.stl` — 66/128, bounds
  `[-12.25,-7.5,0]…[11.75,7.0,8]`; для `asymmetric.hollow.stl` — 5591/11174.
  World-матрица берётся из `osg_model_transform+0xf0`.
- `pw_delete`: перед удалением переключает инструмент на `Edit` (сбрасывает
  `GizmoController+0x189`; иначе `command_delete_selected_model` молча ничего
  не делает), выделяет одну модель по id/точному имени и удаляет её.
  Проверено: из двух моделей осталась одна, меш оставшейся не изменился.
- `pw_scale`: QmlScale `scaleX/Y/Z(value)` задают **абсолютные размеры**, а не
  множители; bridge принимает множители, считает `current*factor`, ставит
  `uniformScale=false` для независимых осей и проверяет before/after.
  Проверено масштабирование и обратное восстановление размеров.
- `pw_mirror`: через `RightClickMenuSubMirror.qml` / `QmlMirror`
  (`xChecked/yChecked/zChecked`, `xMirror/yMirror/zMirror`) — toggle.
  Проверено: `xMirror()` изменил фактические x-координаты вершин
  (−12.25 → 11.75), bounds не изменились из-за центра отражения.
- В probe `callptr` (rawMode 3) исправлен для hex-адресов; добавлены
  `callpick`/`callthis` (использовались для диагностики и последнего
  успешного native-Punch в раунде 81).

**Поправка к раунду 81:** успешный Punch того раунда воспроизводился не на
каждом hollow-меше PWS. В раунде 82 после собственного `pw_hollow` на
`asymmetric.stl` несколько точек, валидных по `pw_geometry`, дали
`onPerforationError` (примерно через 31 с после `createShape`) и затем
`startCrashReport`; при этом native-параметры `PerfParas` совпадали с
успешными. Сплошная модель и готовый `asymmetric.hollow.stl` Punch
обрабатывают успешно. Связка «PWS-Hollow → Punch» остаётся
неподтверждённой; использовать pre-hollowed STL либо сначала проверять
конкретную hollow-геометрию. Это ограничение PWS 4.3.0, не ABI/probe.
*Уточнено в раунде 83: причина — infill в Hollow и слишком большой L2;
см. рабочий рецепт выше.*

## Раунд 81 — 2026-12-29

*Примечание раунда 82: ограничение «одна модель» снято, а воспроизводимость
именно на PWS-Hollow разобрана в раунде 83.*

- `pw_punch` переведён на полностью параметрический native-путь без мыши,
  UI-клика и viewport pick. Новый публичный вызов:
  `pw_punch(point_x, point_y, point_z, normal_x=0, normal_y=0, normal_z=1,
  d1=4, d2=2, l1=2, l2=5, keep=True, timeout_s=20)`.
- Точка/нормаль задаются в мировых координатах PWS. D1/D2/L1/L2/Keep идут
  через `QmlHollowPunch`/`setParas`; далее `currentPage=1`, `updateType`,
  `enablePerforation`, `storePerfoationParas`.
- Раньше брался указатель модели из QML-блока `PerforationParas`
  (`+0x28→+0x20`) — это пустой экземпляр `osg_model_transform`, из-за чего
  был `Shell is too deep`. Рабочий указатель — активный узел
  `slice_manager::osg_model_transform` в поддереве picker-камеры; bridge
  находит его BFS-обходом только по group-подобным классам с RTTI-проверкой.
- В `GizmoController` записываются `+0x138` normal, `+0x144` point,
  `+0x160` активный `osg_model_transform*`, `+0x188/+0x189=1,+0x18a=0`.
  Preview-функция RVA `0x4dbbb0` строит `PerfParas` (`+0x208`), после чего
  `GizmoController::perforate()` RVA `0x4ef340` запускает штатный worker.
- Проверено на чистой `asymmetric.stl` после Hollow (без мыши и pick; см.
  поправку раунда 82 о невоспроизводимости именно PWS-Hollow):
  `point=(-5.469415, 5.220806, 8.0)`, `normal=(0,0,1)`,
  D1=4/D2=2/L1=2/L2=5/Keep=true → в `HoleParas` получены
  point z=3.0 и axis2 z=10.0. Создана `asymmetric.stl_keep1`,
  в логе `onModelPerforated`, без `onPerforationError` и
  `Failed to Add Hole`; progress bar скрыт.
- Ограничение раунда 81: на плате ровно одна модель (снято в раунде 82:
  multi-model по `model_id`).
- В probe добавлены диагностические `callpick`, `callthis`, `callptr`.
  Старый UI-клик/pick оставлен только для диагностики и не используется
  `pw_punch`. Раунд 80 (UI-click `pw_punch(screen_x, screen_y, ...)`)
  историчный и заменён этой реализацией.

## Раунд 80 — 2026-12-29

*Историческая запись; заменено раундом 81.*

**Поправка:** `pw_punch` в этой ревизии использует legacy UI-клик по экранной
координате. Это **не параметрический native-Punch**; он оставлен только как
диагностический/UI-assisted путь. Засчитывать его как выполнение требования
нельзя; цель параметрического Punch открыта заново.

- Добавлен новый MCP tool `pw_punch(screen_x, screen_y, d1, d2, l1, l2, keep)`
  в `server.py`.
- Он требует уже выбранный radio Punch (`currentPage=1`, `currentExpandItem=1`),
  выставляет D1/D2/L1/L2/Keep Hole, делает точный клик по координате со
  скриншота и проверяет новую `_keep`-модель и лог.
- Проверено: вызов с `(528,590)` → `success: true`, создана
  `asymmetric.stl_keep2`, `onModelPerforated`, без `Failed to Add Hole`.
- Первый тест с `(464,711)` после изменения камеры дал `success:false` —
  координату нужно каждый раз брать с актуального скриншота.

## Раунд 78 — 2026-12-29

- Punch успешно выполнен на PWS: настоящий radio Punch выбран, параметры
  D1=4/D2=2/L1=2/L2=5/Keep Hole=true, точный клик по поверхности модели.
- Результат: создана новая модель **`asymmetric.stl_keep1`**, в логе
  `onModelPerforated`, диалога `Failed to Add Hole` нет.
- Подтверждённый порядок занесён в `PWS-ACTION-REQUIREMENTS.md`.

## Раунд 76 — 2026-12-29

- По скриншоту окна найдена реальная активация Punch: radio/checkbox слева
  от строки Punch (не заголовок `QQuickMouseArea` и не `CusCheckBox` Keep Hole).
- Проверено: клик по этому radio переводит `currentExpandItem 0 → 1` и
  `qmlHollowPunch.currentPage 0 → 1`; секция Punch раскрывается сама.
- Обновлён `PWS-ACTION-REQUIREMENTS.md`: перед кликом обязателен скриншот
  окна; координаты проверяются по нему, а не по структуре QML.

## Раунд 69 — 2026-12-29

- Исправлена ошибка анализа: `GizmoController` — это **transform-gizmo**
  (стрелки move/rotate/scale), а не контроллер Punch. Слоты
  `bindSelectedModel/toolBtnClicked` активируют transform-gizmo на выбранных
  моделях и не являются путём для отверстий.
- Из-за повторного импорта в тестовой сцене оказались два `asymmetric.stl` и
  transform-gizmo; `clear_scene` не сработал из-за активного gizmo.
- PWS перезапущен с `Cancel` recovery и одной моделью `asymmetric.stl` (hollow),
  PID 91968. Путь GizmoController для Punch закрыт; дальнейший поиск — только
  `Perforation::PerforationController` / `PerforationParas` / `PerfParas`.

## Раунды 55–56 — 2026-12-29

- `GizmoController::perforate()` вызывает `0x44d3e0`, который возвращает
  статический объект `Perforation::PerforationController` через глобальный
  указатель `mainwindow.dll + 0x3b62560` (в PWS 101856 — `0x7ffe681a3780`).
  Это **не QObject**: `meta_addr` на нём уронил PWS.
- В памяти контроллера лежат vtable/указатели функций; явного QVector3D-поля
  точки не найдено.
- `GizmoController::perforate()` по-прежнему возвращает false с
  `Shell is too deep`; точка должна приходить из скрытого native-поля
  `PerforationParas`/`PerfParas` либо из pick-состояния PerforationController.

## Раунд 53 — 2026-12-29

- Найден глобальный экземпляр `GizmoController`:
  - RVA глобального указателя `mainwindow.dll + 0x3b61898`;
  - в PWS указатель ведёт на QObject класса `GizmoController` (VM size 0x398);
  - подтверждён QMetaObject и слоты `enablePerforation`, `disablePerforation`,
    `setHoverOnModel`, `claimPerforationLeftPress`, `releasePerforationLeftPress`,
    `isPunchPageActive`, `isPunchLeftPanLocked`, `storePerfoationParas`.
- После `currentPage=1 + updateType() + enablePerforation()`:
  `isPunchPageActive=1`, `isHoverOnModel=1`.
- Найден приватный `GizmoController::perforate()` по RVA `0x4ef340`
  (сигнатура `bool __cdecl (void)`, `this` в RCX); в probe добавлен
  `callfn_bool <fn> <this>`.
- Вызов `enablePerforation → storePerfoationParas → perforate()` с
  PerforationParas/AppPicker вернул `false` и диалог `Shell is too deep`.
  Значит, контроллер берёт точку не из AppPicker; нужно найти native-поле точки
  (вероятно, обновляется через windowClicked/нативный hover) либо вызвать
  `onClickPerforation` в правильной точке функции.

## Раунды 49–50 — 2026-12-29

- Найдены реальные QML-модули PWS: `com.anycubic.renderworld`, `com.anycubic.text`.
- Добавлен `qmlingleton <obj> <uri> <typeName> [major minor]` через
  `qmlTypeId()` + `QQmlEngine::singletonInstance()`.
- Для `GizmoController`/`PerforationController`/`SupportGizmoController` и
  версий 0.0/1.0/2.0/1.1/2.1/3.0/15.0 `qmlTypeId` вернул `-1` — типы не
  зарегистрированы как singleton под проверенными URI.
- Проверка `QQmlExpression` отдельно: ветка `__ctor__` (только конструктор, без
  `evaluate`) тоже уронила PWS. Значит, неверен сам вызов конструктора/ABI
  QQmlExpression; путь отключён.

## Раунд 48 — 2026-12-29

- `qmleval` через `QJSEngine::evaluate` заработал: `1+1` возвращает `2`,
  `QJSValue::toString()` читается корректно.
- В глобальном JS engine PWS:
  - `typeof GizmoController === "undefined"`;
  - `typeof PerforationController === "undefined"`;
  - `typeof quickTool === "undefined"`;
  - `typeof $app === "undefined"`.
  Это ожидаемо: context properties/singletons видны только в QML-context объекта,
  а не в глобальном QJSEngine.
- `qqmlctxprop` продолжает стабильно работать; `quickTool.setRootObjet(hw)` не
  помог найти `GizmoController` через `getObject`.

## Раунд 47 — 2026-12-29

- Добавлен `qmlexpr <obj> <expr>` на `QQmlExpression(context, scopeObject, expr, file)`
  + `evaluate()->QVariant`.
- Даже после инициализации выходного QVariant вызов `qmlexpr` падает на `1+1`;
  ABI/конструктор `QQmlExpression` не подтверждён, путь отключён.
- `qmlctxprop` при этом работает стабильно (MSVC member ABI: this first),
  подтверждены context properties `$app`, `$appPicker`, `quickTool`,
  `renderControl`, `sceneManager`, `SoftwareContext`.
- `QuickTool.getObject` не находит GizmoController/PerforationController по имени.

## Раунд 46 — 2026-12-29

- Исправлен ABI вызова `QQmlContext::contextProperty()`: для MSVC-x64
  member-функции, возвращающей QVariant, `this` передаётся первым, скрытый
  return-буфер — вторым. После этого `qmlctxprop` работает без падения PWS.
- Подтверждены QML context properties:
  - `$app` → `AppGlobal`;
  - `$appPicker` → `AppPicker`;
  - `quickTool` → `QuickTool`;
  - `renderControl` → `RenderControl`;
  - `sceneManager` → `SceneManager`;
  - `SoftwareContext`.
- `QuickTool` предоставляет `getObject(QString)`, `getObjectProperty(QString,QString)`,
  `setObjectProperty(QString,QString,QVariant)`. `getObject` для
  `gizmoController/GizmoController/PerforationController/...` вернул `0x0`.
- `GizmoController` не является context property; добавлен `qmleval` через
  `QJSEngine::evaluate`, но expressions `GizmoController`/`PerforationController`/
  `quickTool` там не дали `QObject*` (нужно проверить QML context/singleton
  доступ, а не глобальный JS engine).

## Раунды 44–45 — 2026-12-29

- Проверен размер QVariant через QMetaType: 32 байта.
- Добавлен атрибут `ms_abi` для вызова `QQmlContext::contextProperty()` —
  предположение, что MinGW-ABI не совпадает с MSVC. Это не помогло: вызов
  с `AppGlobal` по-прежнему роняет PWS.
- QML-context путь отключён; остаётся RTTI/vtable/статический экземпляр
  `GizmoController`.

## Раунд 43 — 2026-12-29

- В `mainwindow.dll` подтверждены строки регистрации `GizmoController` и
  `PerforationController` и нативные методы Punch:
  `enablePerforation`, `onClickPerforation`, `disablePerforation`,
  `claimPerforationLeftPress`, `releasePerforationLeftPress`,
  `onModelPerforated` (см. `PWS-INTERNALS.md`).
- `GizmoController`/`PerforationController` не экспортируются `mainwindow.dll`
  и отсутствуют в QML-дереве.
- Добавлена попытка получить QML context property через
  `qmlContext()/QQmlContext::contextProperty()`. Даже для заведомо известного
  `AppGlobal` вызов с нашим ABI уронил PWS; путь исключён до проверки ABI
  возврата `QVariant`/QML context.
- Итог: направление верное (нативный `GizmoController`), но доступ к нему пока
  не найден; дальнейшие blind-вызовы контекста опасны.

## Раунд 42 — 2026-12-29

- Установлено по GUI-проверке пользователя: `QmlHollowPunch.currentPage = 1` только
  переключает видимую вкладку Punch и **не активирует инструмент**.
- В `mainwindow.dll` найдены имена нативных функций, которые вызывает GUI:
  - `GizmoController::enablePerforation()`;
  - `GizmoController::disablePerforation()`;
  - `GizmoController::onClickPerforation()`;
  - `GizmoController::onEnablePerforation`;
  - `GizmoController::onModelPerforated`;
  - `GizmoController::claimPerforationLeftPress`;
  - `GizmoController::releasePerforationLeftPress`;
  - `isPunchPageActive`, `isPunchLeftPanLocked`.
- Эти методы не экспортируются `mainwindow.dll` (у DLL всего 13 экспортов); это
  внутренние C++ методы, поэтому прямой вызов по `GetProcAddress` невозможен без
  поиска экземпляра/адреса.
- `QmlHollowPunch.currentPageChanged` через `emit0` не эмитится: notify-сигналы
  QML не являются вызываемыми слотами в нашем bridge.
- `QQmlConnections_QML_490.onSyncPerforation()` вручную вызывается, но progress
  bar `Punching Model` не снимает.
- Созданы `PWS-INTERNALS.md` (карта объектов/функций) и этот журнал.

## Раунды 35–41 — 2026-12-29

- Через `osg::ComputeBoundsVisitor` получены реальные мировые bounds модели:
  `X −12.25…11.75`, `Y −7.5…7.0`, `Z 0…8`.
  - требовался `TraversalMode = 2 (TRAVERSE_ALL_CHILDREN)`;
  - `getBoundingBox` экспортируется как
    `?getBoundingBox@ComputeBoundsVisitor@osg@@QEAAAEAV?$BoundingBoxImpl@VVec3f@osg@@@2@XZ`.
- Добавлены команды probe: `osgbounds`, `osgnum`, `osgchild`, `osgtree`.
  - `osgtree` с `className/getChild` один раз уронил PWS; от рекурсивного обхода
    отказались в пользу `osgbounds` по корню сцены.
- `pw_slice` подтверждён по `LayerImageService: updated slicer`.
- `pw_save_slice` подтверждён файлом `.pp1m` (155967 байт), UVtools PASS.
- Событийный слой: `pw_events`, `pw_launch`; `pw_status` содержит события и
  диалоги; `pw_launch` возвращает `pws_started → scene_file_dialog →
  open_scene_dialog`.
- `pw_launch` исправлен: не запускает второй PWS при живом процессе и
  недоступном probe pipe.

## Раунды 30–34 — 2026-12-29

- `pw_hollow` проверен (`TASK_HOLLOW_MESH`, поля Wall/Accuracy/Cell/Radius).
- `Perforation::PerforationParas` — полный QML API:
  `r1, r2, e1, e2, type, keep`, сигнал `parasChanged`, методы `paras/get` and
  `getParas`; никаких координат/точки в QML-обёртке нет.
- Проверены без успешного Punch:
  - `AppGlobal.setPoint(pos,nor,lock)` с точками по центру и по шести внешним
    граням с нормалями;
  - `PhotonFrameBufferObject.onPosChanged(x,y,buttons)` с `buttons=0/1`,
    с press-release и с удержанием нажатой кнопки;
  - `AppPicker.faceID=0…10`, `point3D` и `pickEnable=true`;
  - `HollowPunchingWindow.setParas/updateType/hollow`, `initHollowParas`;
  - `QmlHollowPunch.currentPage=1`, QML-поля D1/D2/L1/L2, `Keep Hole=true`;
  - `GlobalProgressBar.finishWork`, `doCancelProcessbar`, `clickCancel=true`.
- Все попытки `perforateModel` дают `onPerforationError` /
  `Shell is too deep`; progress bar остаётся, `_keep`-модель не создаётся.
- Выяснено: прогресс-бар `Punching Model` — признак старта операции, но не
  доказательство валидной точки. Ручной Punch пользователя в GUI завершается
  почти мгновенно; прямой вызов из bridge — нет.

## Раунды 1–29 — базовая реализация

- Создан in-process probe `tools/pws-probe/pws_probe.cpp/.dll`: named pipe
  `\\.\pipe\pws_probe_<pid>`, Qt QObject tree, QMetaObject-сигнатуры и вызовы
  из GUI-потока.
- Исправлена работа с `QT_NO_DATA_RELOCATION`: родительский metaobject через
  getter, иначе падение Qt6Quick.
- Реализованы и проверены прикладные инструменты:
  - `pw_models`, `pw_open`, `pw_clear_scene`, `pw_select`;
  - `pw_rotate` (после `PlaceManager.currentPage=1`, методы `QmlRotate.rotateX/Y/Z`);
  - `pw_layout` (кнопка Layout All через `emit0`);
  - `pw_orient`, `pw_repair`, `pw_prepare` (end-to-end 180 с);
  - `pw_support` с пресетами Light/Medium/Heavy, `support_angle`,
    `platform_only`;
  - `pw_printer`, `pw_resins`, `pw_resin`, `pw_check_slice`;
  - `pw_env`, `pw_scan`, `pw_controls`.
- `pw_screenshot` заменён камерным QImage-снимком
  (`PhotonFrameBufferObject.modelPrevImage`, 800×600); desktop screenshots не
  используются.
- Recovery-окна: `Scene File` (Restore/Cancel), `Open Scene` (Discard/OK).
- В bridge probe добавлены:
  - типы QVariant-аргументов (`s:`/`i:`), QVector2D/QPoint-декодирование;
  - `emit0` для сигналов QML-кнопок; `syncrotate`, `setvec3`, `grabimage`;
  - чтение свойств с записью `setprop_addr`, вызовы `callany0`;
  - локале-независимый парсинг чисел (исправлено чтение `7.526024` и
    `0.067596`).
- Исправлена ошибка выгрузки probe: `FreeLibrary` до `quit` pipe-потока;
  серверный `bridge.close()` не завершает поток — использовать `shutdown()`.

## Известные ограничения

- Desktop-клики/координаты/UIA намеренно не переносятся.
- `pw_punch` реализован параметрически (мировая точка + нормаль), без мыши;
  текущая версия поддерживает одну модель на плате.
- Новый `pws-bridge-mcp` ещё не зарегистрирован в DSH-профиле: активен старый
  `photon-workshop-mcp`. В новом `server.py` также нужно добавить stdio-запуск
  (`mcp.run()`), чтобы его можно было подключить как MCP-сервер.
- Нативный save идёт через диалог PWS; путь вводится в его окно, а не
  кликами по интерфейсу (это единственное исключение для нативного Save).
