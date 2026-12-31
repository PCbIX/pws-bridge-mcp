# PWS action requirements / чеклист перед каждым действием

Правило: перед любым действием в PWS открыть этот файл и проверить пункты.
Не полагаться на предыдущий вызов, память или предположение о состоянии GUI.
После действия фиксировать фактические результаты (модели, лог, диалог).

## 0. Общие проверки перед действием

- [ ] PWS запущен; bridge/pipe отвечает.
- [ ] Знать **точное** число моделей и их имена (`pw_models`); для операций с одной
      моделью на сцене должна быть ровно одна, без случайных дублей.
- [ ] Нет активного transform-gizmo, если действие не про трансформацию.
- [ ] Нет висящего `GlobalProgressBar`/модалки, влияющей на действие.
- [ ] Не использовать реальный курсор мыши; фоновый ввод — только если он реально
      принимается PWS (проверить чтением состояния). `pwlib._smooth_move` —
      реальный курсор, запрещён без явного разрешения.
- [ ] Не выполнять повторный `pw_open` без `clear_scene`, если сцена не пуста.
- [ ] После сбоя/исключения — проверить, жив ли PWS, и перезапустить при
      необходимости.

## 1. Загрузка / открытие / очистка

- [ ] `pw_open(path, clear_scene=True)` — только на пустой сцене или после
      успешного `pw_clear_scene`.
- [ ] `pw_clear_scene` не вызывать при активном transform-gizmo: он может
      блокировать очистку (timeout).
- [ ] После загрузки проверить `pw_models`: count и имена.
- [ ] Стартовые диалоги (`Scene File`, `Open Scene`) обрабатывать через
      `pw_launch`/`pw_recovery`/`pw_open_scene`; не продолжать при открытой
      модалке.

## 2. Выбор модели

- [ ] Список: `pw_select('all')` или по id.
- [ ] Не считать выбор в списке привязкой к transform-gizmo/Punch.
- [ ] `GizmoController.bindSelectedModel`/`toolBtnClicked` не использовать для
      Punch: это transform-gizmo (стрелки move/rotate/scale).

## 3. Hollow

- [ ] Панель `Hollow/Punch` открыта.
- [ ] Вкладка/секция **Hollow** активна (не Punch).
- [ ] Одна выбранная модель.
- [ ] Параметры: wall thickness, accuracy, cell size, structure radius.
- [ ] Для обычного BCC-Hollow не передавать `lattice_structure=2` (это None,
      оболочка без решётки). Дефолты: `lattice_structure=0` (BCC), CS=10.0,
      SR=1.0, `filter_type=0` (Number), `max_cavity_number=50`.
- [ ] После вызова проверить read-back `fields_after`, `hollow_filterType_after`,
      `hollow_maxCavityNum_after` и геометрию через `pw_geometry`; лог PWS в
      новом процессе может не сбрасываться, `log_evidence=null` не означает
      отсутствие Hollow.
- [ ] После вызова ждать завершение `TASK_HOLLOW_MESH` в логе; проверить
      фактическое поле/геометрию, а не только возврат вызова.
- [ ] Для BCC-моделей (режим по умолчанию, `lattice_structure=0`, CS=10.0,
      SR=1.0) Punch возможен, но требует запаса: локальная толщина должна
      быть не меньше `L2 + 0.05 мм`. Исторические 9 Punch при стенке 1.5 мм
      и `l2=1.5` выполнены до появления этого guard; текущий вызов с такими
      параметрами будет отклонён до preview, если явно не передан
      `allow_deeper_than_wall=true` для осознанного сквозного слива.
      `lattice_structure=2` отключает решётку и даёт чистый двухслойный меш
      (494 вершины/980 треугольников, части 66+428) — использовать только
      когда нужна именно пустая оболочка без infill. Не считать это
      обязательным условием для Punch.
- [ ] Обычно `L2` должна быть меньше локальной толщины стенки минимум на 0.05 мм;
      при недостаточном запасе PWS может дать `Shell is too deep` или
      `startCrashReport`. Для стенки 2 мм используйте L2 <= 1.95, для
      измеренной 1.5 мм — L2 <= 1.45 (лучше 1.4 и меньше).
      Исключение — намеренный сквозной слив через тонкую BCC-стенку:
      `allow_deeper_than_wall=true` (проверено на 1.5 мм с L2=2.6 при
      активном render-pump). Внутренняя проверка PWS сохраняется: после
      `Shell is too deep` проверить геометрию и точку, не повторять вслепую.

## 4. Punch — параметрический native-путь (verified 2026-12-29)

### 4.1. Предусловия

- [ ] PWS запущен, bridge/pipe отвечает.
- [ ] На плате может быть несколько моделей; для multi-model передайте
      `model_id` (или выделите ровно одну). Bridge сопоставляет модели по id
      с `osg_model_transform` в порядке BFS picker-камеры (проверено на двух
      solid-копиях).
- [ ] Целевая модель — solid, pre-hollowed STL или PWS-Hollow из §3: проверены
      и BCC (`lattice_structure=0`, l2 по стенке), и clean-оболочка
      (`lattice_structure=2` → `pw_punch(... l2=2)`).
- [ ] Точка `(point_x, point_y, point_z)` задана в **мировых координатах PWS**
      и лежит на поверхности целевой модели; нормаль направлена наружу.
      Проверка идёт по `pw_geometry`/треугольникам; точка дальше 0.75 мм от
      поверхности отклоняется до запуска worker.
- [ ] Мост дополнительно проверяет локальную толщину стенки вдоль `-normal`;
      по умолчанию требуется `local_thickness >= L2 + 0.05 мм`, иначе Punch
      отклоняется до native preview. `allow_deeper_than_wall=true` разрешён
      только для намеренного сквозного слива; не обходить проверку случайно
      и не повторять Punch после `PWS did not create preview`.
- [ ] Нет видимого `GlobalProgressBar` от предыдущей операции: `pw_punch` ждёт
      его скрытия до заданного `timeout_s`, затем работает.
- [ ] Не использовать мышь/UI-клик/Pick для получения результата Punch.

### 4.2. Публичный вызов

```text
pw_punch(point_x, point_y, point_z,
         normal_x=0.0, normal_y=0.0, normal_z=1.0,
         d1=4.0, d2=2.0, l1=2.0, l2=5.0,
         keep=True, timeout_s=20.0, model_id=None)
```

Точка и нормаль — не экранные координаты. Инструмент не зависит от камеры,
`setPointerInsideView`, `AppPicker`, `AppGlobal.setPoint` или QML-объекта
`PerforationParas` как источника pick-точки.

### 4.3. Что делает bridge

- [ ] Задаёт `QmlHollowPunch`: `outDiameter`, `insideDiameter`,
      `extenLengthL1`, `grooveDepthL2`, `keppHole`; вызывает `setParas()`.
- [ ] `qmlHollowPunch.currentPage=1`, `HollowPunchingWindow.updateType()`,
      затем `GizmoController.enablePerforation()` и
      `storePerfoationParas(PerforationParas*)`; после store — пауза ≥0.3 с.
- [ ] Находит активный `slice_manager::osg_model_transform` BFS-обходом
      поддерева picker-камеры (`*(mainwindow+0x3b6ba20)+0x250`), только по
      group-подобным классам и с RTTI-проверкой. QML-блок
      `PerforationParas+0x28→+0x20` для этого **не подходит** (пустой
      экземпляр).
- [ ] Сначала выбирает целевую модель (`select(model_id)`), затем валидирует
      точку по её мешу и только потом готовит Punch.
- [ ] Пишет в `GizmoController`: `+0x138` normal (3 float), `+0x144` point
      (3 float), `+0x160` найденный `osg_model_transform*`, `+0x188=1`;
      проверяет, что `+0x189=1`, `+0x18a=0`.
- [ ] Вызывает preview-функцию RVA `0x4dbbb0` в GUI-потоке, получает
      `GizmoController+0x190` и `PerfParas+0x208`; проверяет, что preview
      создан.
- [ ] Вызывает `GizmoController::perforate()` RVA `0x4ef340` в GUI-потоке.
- [ ] Пока worker ждёт, bridge делает render-pump (`QQuickItem::update` +
      `QCoreApplication::processEvents` на `PhotonFrameBufferObject`). Окно
      должно быть видимым/экспонированным, но его нельзя активировать, поднимать
      TOPMOST, двигать или менять размер. Проверено в фоне без UIA.
      Без кадра worker может получить пустой `trianglesProp` и уронить renderer.
- [ ] QML-параметры (`outDiameter`, `insideDiameter`, `extenLengthL1`,
      `grooveDepthL2`, `keppHole`) пишутся ТОЛЬКО после `currentPage=1` и
      `updateType`; затем читаются обратно, вызывается `setParas`, и
      `PerforationParas` проверяются по `r1=d2/2, r2=d1/2, e1=l2, e2=l1,
      keep`. При расхождении операция прекращается до preview. Недостаточно
      проверить только `success=true`: PWS раньше молча резал L2=1.0.
- [ ] Валидатор точки пропускает треугольники нулевой площади; это
      устраняет деление на ноль на BCC-меше после первого Punch.

### 4.4. Проверка результата

- [ ] Для `keep=True` появилась новая модель `*_keepN`; для `keep=False`
      новых моделей нет, а геометрия исходного меша изменилась (verified:
      66→114 вершин, 128→224 треугольника на solid `asymmetric.stl`).
- [ ] Для PWS-Hollow verified: clean-Hollow 494→554 вершины / 980→1104
      треугольника при `keep=False`; `keep=True` даёт `_keep1`. Оба режима
      проверены публичными `pw_hollow`/`pw_punch`, без ошибок в логе.
- [ ] Для multi-model изменилась только целевая модель; контрольная осталась
      прежней (verified: `model_id=1`, модель 0 не изменилась).
- [ ] В логе после начала операции есть `onModelPerforated` и **нет**
      `onPerforationError` / `startCrashReport`.
- [ ] `FailedToAddHoleDialog` пуст; `GlobalProgressBar` в итоге не видим.
- [ ] `success:true` в ответе `pw_punch` означает одновременное выполнение
      этих условий.
- [ ] При ошибке не подменять точку/модель наугад; вернуть фактические
      `point/normal/model_transform`, лог и состояние диалогов.

### 4.5. Не использовать для результата

- [ ] Старый UI-клик мышью по экранной координате (`pwlib.click_xy`) — только
      диагностика.
- [ ] `AppGlobal.perforateModel(PerforationParas* QML-обёртки)` — даёт
      `Shell is too deep`/падение, так как использует не тот экземпляр модели.
- [ ] `PerforationParas.getParas()`/`PerfParas` blind offsets,
      `AppGlobal.setPoint`, `AppPicker` как источник пика.
- [ ] `GizmoController.bindSelectedModel/toolBtnClicked` — это transform-gizmo,
      не Punch.

### 4.6. Геометрия и сценовые операции

- [ ] `pw_geometry(model_id, include_mesh, include_normals)` возвращает
      `bounds`, `parts`, `vertex_count`/`triangle_count`, вершины/треугольники
      в мировых координатах и (опционально) face normals. Для выбора точки
      Punch используйте именно эти данные; сверяйте `bounds` с `osgbounds`.
- [ ] Точка на поверхности должна быть подходящей для Punch: verified
      `(-0.988533, 3.706999, 8.0)` на asymmetric.stl; вторая точка
      `(-5.469415, 5.220806, 8.0)` на том же clean-Hollow не прошла.
- [ ] `pw_delete(target)`: сначала выйти из Punch (кнопка `Edit`,
      `GizmoController+0x189=0`), затем select + `command_delete_selected_model`.
      Проверить, что удалена ровно одна модель и меш оставшейся не изменился.
- [ ] `pw_scale(factor_x, factor_y, factor_z)`: помнить, что QmlScale
      `scaleX/Y/Z(value)` — **абсолютные размеры**, не множители; bridge
      умножает текущие размеры на factor, ставит `uniformScale=false` и
      проверяет before/after.
- [ ] `pw_mirror(axis, enabled)` — toggle через `RightClickMenuSubMirror`/
      `QmlMirror`; проверять не только флаг, но и изменившиеся вершины.

## 5. Поддержки / layout / orient / repair

- [ ] Предусловия соответствующего инструмента (одна модель/выбор/параметры).
- [ ] Панель нужного инструмента активна: открывать через
      `LeftPanelManager.switchPlacingPage/switchEditPage/switchHollowPage`, а не
      через медленный поиск кнопки по подписи. Layout — прямой
      `QmlLayout.layoutAll()` (проверено: ~1.4 с на двух моделях).
- [ ] После — проверить модели/лог; для slice — `pw_check_slice`/UVtools.

## 6. Слайс

- [ ] Модель подготовлена; support/hollow завершены.
- [ ] Нет открытых модалок (`pw_events`/`pw_status`).
- [ ] Запустить `QmlSlice.ClickSliceButton` (fallback — кнопка `Slice Plate`);
      ждать `LayerImageService: updated slicer`.
- [ ] Проверить файл (`pw_check_slice`, UVtools), не считать флаг `bSlicefile`
      доказательством.

## 7. Сохранение

- [ ] Слайс готов; путь задан; не перезаписывать чужой файл без запроса.
- [ ] Минимум Win32-диалог PWS `Save to Disk`; проверить размер/файл.

## 8. Запрещено / опасно

- [ ] Реальный курсор/`SetCursorPos`/`pwlib._smooth_move`/`_hover_click`.
- [ ] `currentPage=1` сам по себе без `updateType`/`enablePerforation`/`storePerfoationParas`.
- [ ] `GizmoController.bindSelectedModel/toolBtnClicked` как Punch.
- [ ] Слепые записи в `PerforationParas`/`PerfParas` и вызовы по неизвестным
      offsets.
- [ ] Повторный импорт без очистки; удаление при активном Punch без выхода
      из инструмента (`pw_delete` сначала вызывает Edit).
- [ ] `PerforationParas.getParas()` в `AppGlobal.perforateModel`.
- [ ] `FreeLibrary` без `quit` pipe-потока.

## 9. Статус Punch

Параметрический `pw_punch(point, normal, D1/D2/L1/L2/keep, model_id)` работает
через in-process bridge, без мыши и UI-pick. Подтверждено на solid
`asymmetric.stl` (`keep=True` и `keep=False`), на pre-hollowed
`asymmetric.hollow.stl`, на двух solid-моделях и в финале на реальных
Back/Cover.

PWS-Hollow → Punch: BCC (`lattice_structure=0`, CS=10, SR=1) и
clean-оболочка (`lattice_structure=2`) поддерживаются. Обычный guard —
`local_thickness >= L2 + 0.05 мм`; для сквозного слива через стенку 1.5 мм
использован `allow_deeper_than_wall=true` с L2=2.6. Слишком большая L2 или
неподходящая точка/нормаль всё равно могут дать `Shell is too deep`; после
этого не повторять Punch вслепую и проверять геометрию.

Проверено 31.12.2026: публичный `pw_punch` больше не принимает опасные
experimental-флаги (AppGlobal/release-slot/window-click/left-release/press).
Back — 8/8 отверстий, Cover — 2/2 (ray-check с запасом 1 мм под внутренней
стенкой). `allow_deeper_than_wall` доступен, потому что финальные сливные
отверстия требуют его. MCP-сервер зарегистрирован как `pws-bridge`
(`mcp__pws-bridge__*`).
