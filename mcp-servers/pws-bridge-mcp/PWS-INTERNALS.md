# PWS internals — объекты, функции и точки входа

PWS 4.3.0, Qt 6.10.2, x64. Это рабочая карта для переноса функций в
in-process bridge. Термины: **verified** — проверено на живом PWS; **candidate** —
найдено, но не подтверждено; **blocked** — недоступно или опасно.

## 1. Как устроен доступ

- `tools/pws-probe/pws_probe.cpp/.dll` инжектируется в `AnycubicPhotonWorkshop.exe`.
- Pipe: `\\.\pipe\pws_probe_<pid>`; команды строки, ответы JSON.
- Вызовы Qt-методов идут в GUI-поток через временный subclass `GWLP_WNDPROC` +
  `SendMessageTimeoutW` (`gui_metacall`). QML-сигналы кнопок — через `emit0`.
- `QObject`-дерево ограничено 16000 узлами; `QQuickItem x/y/width/height`
  через `prop_addr` не читаются.
- Нельзя вызывать `FreeLibrary`, пока pipe-поток DLL жив: сначала `quit` /
  `shutdown()`, потом выгрузка.

## 2. Ключевые объекты

| Объект / класс | Роль | Проверено |
|---|---|---|
| `AppGlobal` | главный фасад сценовых операций: импорт, починка, hollow, support, layout, slice, save | verified |
| `ModelListDataModel` | список моделей; `getAllModels`, `getAllModelsIds`, `getModelForId`, `selectOne`, `size_x/y/z`, `modelSelectedCount` | verified |
| `ModelData` | одна модель: `name`, `id`, `selected`, `visible`, `status`, `supportStatus`, `meshSupported`; позиции/матрицы **нет** | verified |
| `command_manager` | внутренние команды; `command_delete_selected_model`, `command_rotmatrix_model`, `command_punch_model` | частично |
| `PhotonFrameBufferObject` (PFBO) | 3D-вьюпорт, сцена `scene: osg::Group*`, камера, hover | verified |
| `PhotonFrameBufferObject.onPosChanged(int x,int y,int buttons)` | QML-обработчик позиции/кнопок | verified, но Pick/Punch не активирует |
| `PhotonFrameBufferObject.getHoverMousePosition() -> QPoint` | последняя позиция мыши во вьюпорте (напр. 2198,761 / 1446,533) | verified |
| `PhotonFrameBufferObject.capturePrev/captureScenePrev` + `modelPrevImage`/`prevSceneImage` | камерные QImage-снимки; после slice `modelPrevImage` 800×600 | verified |
| `PhotonFrameBufferObject.boxSelect(x0,y0,x1,y1,key)` | выделение рамкой в сцене | вызван, результат не подтверждён |
| `AppPicker` | QML-объект с `pickEnable`, `facesCount`, `vertsCount`, `faceID`, `point3D`, `angle`, сигналами `*Changed` | свойства читаются; для Punch не сработал |
| `AppGlobal.setPoint(QVector3D pos,QVector3D nor,bool lock)` | координатная точка; `callResult -79`; `AppPicker` не меняет | verified call; Punch нет |
| `AppGlobal.perforateModel(const Perforation::PerforationParas*)` | запускает Punch (`Punching Model`) | не рабочий путь для QML-обёртки/`getParas()`; использует не тот экземпляр модели, см. §3 |
| `Perforation::PerforationParas` | QML-обёртка параметров Punch: `r1,r2,e1,e2,type,keep`, `get()`, `getParas()` | verified; точка/нормаль живут в native `PerfParas` после preview |
| `Perforation::PerforationController` | нативный контроллер перфорации | найден в строках; доступа из QML-дерева нет |
| `GizmoController` | **transform-gizmo** (move/rotate/scale); перфорационные слоты `enablePerforation`, `storePerfoationParas` и приватный `perforate()` используются в native Punch-пути §3 | verified |
| `GlobalProgressBar` | `processMsg`, `_status`, `maxProgressValue`, `clickCancel`; `finishWork`, `doCancelProcessbar` | verified; progress Punch не снимает |
| `QQmlConnections_QML_490` | QML-связка панели: `onSyncPerforation()` | вызвана вручную; progress не снят |
| `HollowPunchingWindow` | окно Hollow/Punch: `qmlHollowPunch`, `latticeStructure`, `currentExpandItem`; `initHollowParas`, `updateType`, `hollow`, `setParas` | verified метаданные; `hollow/0` через generic call не найден как invokable |
| `QmlHollowPunch` | поля `currentPage`, `outDiameter`, `insideDiameter`, `extenLengthL1`, `grooveDepthL2`, `keppHole` | verified; `setParas` переносит значения в `PerforationParas` |
| `PlaceWindow` / `PlaceManager` | размещение/трансформации; `currentPage=1` — окно Rotate | verified |
| `RotateModelWindow.qmlRotate` | `QmlRotate.rotateX/Y/Z`, `reset`, `rotateByFace` | verified (после `PlaceManager.currentPage=1`) |
| `LayoutModelWindow.qmlLayout` | `QmlLayout.layoutAll()` — прямой вызов после `PlaceManager.currentPage=4`; проверено на двух моделях (~1.4 с) | verified |
| `LeftPanelManager` | `switchPlacingPage(type)`, `switchEditPage`, `switchHollowPage` — прямой контроллер; в QML доступен как `qmlViewManager.leftPanelManager` (QmlViewManager — QML-singleton, не узел дерева); fallback — QML-сигнал кнопки | verified (placing/edit/hollow) |
| `SupportConfWindow` | `qmlSupport`, `currentSupportScript`, `SupportProfileManager` | verified |
| `SupportProfileManager` | `active_support`, `loadSupport(path)`, `version` | `loadSupport("Light")` — ошибка, нужен путь |
| `SlicedSettingPrinter` | `saveToDisk/0`, `return3DEditor`, `get_sliced_suffix`, `qmlSlice` | verified |
| `SlicedSettingItem` | `bSlicefile` (не отражает готовность слайса), `printOptionsConfig`, `qmlSlice`, `currentPlateData` | verified |
| `PrintOptionsConfig` | 11 опций принтера | verified; layer/exposure там нет |
| `AppGlobal.slicePlate/0` | прямой запуск слайса | падал при вызове без UI-контекста; рабочий путь — кнопка Slice Plate |
| `AppGlobal.isCurrentPlateSliced/0` | флаг слайса | не равен факту появления `LayerImageService: updated slicer` |

## 3. Punch: нативный параметрический путь

> **Рабочий параметрический путь (verified 2026-12-29, раунд 82).**
> `pw_punch(point_x, point_y, point_z, normal_x, normal_y, normal_z, ...,
> model_id=None)` не использует мышь, UI-клик или ray-pick:
>
> 1. `_choose_model(model_id)` сортирует модели по id и сопоставляет их с
>    узлами `osg_model_transform` из BFS picker-камеры. При нескольких
>    моделях нужен `model_id` (или ровно одна выделенная).
>    `_validate_surface_point` читает меш выбранной модели и отклоняет
>    точку дальше 0.75 мм от её поверхности до запуска worker.
> 2. Bridge выбирает целевую модель (`select(id)`), после чего
>    `HollowPunchingWindow.qmlHollowPunch` получает D1/D2/L1/L2/Keep;
>    `setParas`; `currentPage=1` + `updateType`; затем
>    `GizmoController.enablePerforation()` и
>    `storePerfoationParas(PerforationParas*)`; пауза 0.4 с.
> 3. В `GizmoController` пишутся мировые точка/нормаль и выбранный узел:
>    `+0x138` normal (3×float), `+0x144` point (3×float),
>    `+0x160` osg_model_transform*. `+0x188=1`; `+0x189=1` уже выставлен
>    `enablePerforation`, `+0x18a` был сброшен при завершении прошлой
>    операции. Это **не** указатель из QML-блока
>    `PerforationParas+0x28→+0x20` (тот экземпляр пустой).
> 4. RVA `0x4dbbb0` (`bool fn(this)` в GUI-потоке) строит preview:
>    создаёт `GizmoController+0x190` и `PerfParas+0x208`; в `HoleParas`
>    `+0x68` становится `point - grooveDepthL2*normal`, `+0x74` —
>    `point + extenLengthL1*normal`. R=(1,2,2,5) при D1=4,D2=2,L1=2,L2=5.
> 5. RVA `0x4ef340` — `GizmoController::perforate()`, `bool fn(this)`.
>
> **Проверено в раунде 82:**
> - solid `asymmetric.stl`: `keep=True` → `asymmetric.stl_keep1`;
>   `keep=False` → новых моделей нет, исходный меш 66→114 вершин /
>   128→224 треугольника;
> - две solid-копии, `model_id=1`, `keep=False` → изменилась только модель 1
>   (66→114 вершин), модель 0 осталась байт-в-байт той же;
> - готовый `asymmetric.hollow.stl`, точка `(-8.25,-1,8)` → `_keep1`.
> Все успешные случаи дали `onModelPerforated` без `onPerforationError`,
> без `Failed to Add Hole`; `GlobalProgressBar` в итоге не видим.
>
> **PWS-Hollow recipe (verified, round 83; уточнено round 85):**
> - Нативный enum `HollowPunchingWindow.latticeStructure`: `0 = BCC`
>   (по умолчанию, создаёт внутреннюю решётку), `1 = FCC`,
>   `2 = None` (чистый двухслойный Hollow без решётки). Mapping подтверждён
>   по панели (при native 0 выбран UI BCC), по трём частям геометрии для 0
>   и 494 вершинам/980 треугольникам для 2. Для 1 отдельная геометрия
>   не проверялась.
> - `pw_hollow` использует BCC по умолчанию: `lattice_structure=0`,
>   `cell_size_mm=10.0`, `structure_radius_mm=1.0`. Punch на BCC работает:
>   на модели со стенкой 1.5 мм и решёткой успешно 9 отверстий при
>   `d1=3, d2=2, l1=2, l2=1.5, keep=False`.
> - `L2` должна соответствовать толщине стенки. Для стенки 2 мм успешно
>   `L2=2.0`; при `L2=5.0` PWS через ~31 с после `createShape` выдаёт
>   `onPerforationError` и затем `startCrashReport`.
> - Проверенный публичный путь:
>   `pw_hollow(2.0,1.0,8.0,2.0,lattice_structure=2)` →
>   `pw_punch(-0.988533,3.706999,8.0, normal=(0,0,1),
>   d1=4,d2=2,l1=2,l2=2.0)`.
>   `keep=True` → `asymmetric.stl_keep1`;
>   `keep=False` → новых моделей нет, меш 494→554 вершины /
>   980→1104 треугольника; оба с `onModelPerforated` без ошибок.
> - Точка важна: повторная точка `(-5.469415,5.220806,8.0)` на том же чистом
>   Hollow не прошла. Для новых точек использовать `pw_geometry` и
>   проверять локальную геометрию/стенку.

Найдено в строках `plugins/mainwindow.dll` (не QMetaObject, не экспорты DLL):

```text
GizmoController::enablePerforation()
GizmoController::disablePerforation()
GizmoController::onClickPerforation()
GizmoController::onEnablePerforation
GizmoController::onModelPerforated
GizmoController::claimPerforationLeftPress
GizmoController::releasePerforationLeftPress
GizmoController::storePerfoationParas
isPunchPageActive
isPunchLeftPanLocked
syncPerforation
perforateModel / undoPerforation
```

Также в строках:

```text
Perforation::PerforationController
Perforation::PerforationShape::createShape
Perforation::setModelProperty(...)
AppWorker::perforateModel(const Perforation::PerforationParas*)
```

Установлено (round 69): `GizmoController` — **transform-gizmo** (стрелки
move/rotate/scale). Его `bindSelectedModel/toolBtnClicked` активируют transform
гизмо, а не Punch. Однако перфорационные слоты `enablePerforation`,
`storePerfoationParas` и приватный `perforate()` относятся к Punch-пути и
используются в параметрическом вызове выше. `Perforation::PerforationController`
остаётся нижним контроллером, но для параметрического вызова его прямой
доступ не нужен.

`QmlHollowPunch.currentPage` — визуальная вкладка. Для native-параметрического
пути она выставляется вместе с `updateType`, `enablePerforation` и
`storePerfoationParas`; сам по себе `currentPage=1` не заменяет эти вызовы.

Методы `GizmoController` **не экспортируются** `mainwindow.dll` (из DLL всего 13
экспортов), поэтому нужен один из путей:

1. найти экземпляр/singleton `GizmoController` через QML context property или
   свойство другого QObject;
2. найти EAT/таблицу функций по строкам/RTTI и вызвать по адресу (требует
   РЕ и проверки ABI);
3. найти фасадный слот `Perforation::PerforationController` / `AppGlobal`, который
   сам вызывает `GizmoController` (пока в QML-метаданных не найден).

Найдено (verified): `GizmoController` — QObject, создаётся в
`GizmoController::RegisterTypes` (код около `0x44d460`), его глобальный указатель
лежит в `mainwindow.dll + 0x3b61898` (в PWS 101856: `0x1890bca85b0`).
QMetaObject доступен через `meta_addr <ptr>`; слоты `enablePerforation`,
`disablePerforation`, `setHoverOnModel`, `claimPerforationLeftPress`,
`releasePerforationLeftPress`, `storePerfoationParas`, `isPunchPageActive`,
`isPunchLeftPanLocked` работают. После `currentPage=1 + updateType` и
`enablePerforation` получаем `isPunchPageActive=1`.

Приватный `GizmoController::perforate()` — RVA `0x4ef340`,
`bool __cdecl (void)`; вызывается через `callfn_bool <base+0x4ef340> <gz>`.
Он проверяет поля `this+0x188/0x189/0x18a/0x190` и вызывает внутренний Punch.
Для него обязательны активный `PerfParas`, построенный preview-функцией
RVA `0x4dbbb0`, и правильный `osg_model_transform*` в `+0x160`. Старые
попытки с `AppGlobal.perforateModel(qmlWrapper)` падали/давали
`Shell is too deep`, потому что использовали QML-блок с пустым экземпляром
модели, а не активный узел сцены.

Проверено: в строках есть `register GizmoController`,
`register PerforationController`, `register SupportGizmoController` и
`gizmoController.h` (это путь к исходнику, не подтверждённое context property).
Попытка `qmlctxprop` через `qmlContext()/QQmlContext::contextProperty()` сначала
ронила PWS; причина — неверный ABI member-функции с QVariant-возвратом.
Исправлено: `this` первым, скрытый return-буфер вторым (MSVC-x64). После этого
`qmlctxprop` работает.

Подтверждённые QML context properties:

| имя | объект | примечание |
|---|---|---|
| `$app` | `AppGlobal` | главный фасад сцены |
| `$appPicker` | `AppPicker` | pick-объект |
| `quickTool` | `QuickTool` | `getObject/getObjectProperty/setObjectProperty` |
| `renderControl` | `RenderControl` | рендер-контроллер |
| `sceneManager` | `SceneManager` | сцена/файл |
| `SoftwareContext` | `SoftwareContext` | рендер-контекст |
| `quickTool.getObject("gizmoController")` и варианты имён | `0x0` | по имени не находится |

`QJSEngine::evaluate` через `qmleval` добавлен, но глобальный JS engine не видит
QML-context/singleton `GizmoController`/`PerforationController`; нужен
`QQmlExpression` с конкретным `QQmlContext` или `QQmlEngine::singletonInstance`.
Попытка `qmlexpr` через `QQmlExpression` с `GizmoController` уронила PWS;
конструктор/evaluate этого класса требуют проверки ABI, путь временно отключён.

## 4. AppGlobal: сигналы Punch

```text
commandModelPunch(int, PerforationParas, QList<osg::Node*>, QList<osg_geometry*>)
modelPerforated(int)
modelUnperforated(int)
perforationError(int)
perforationSuccess(int)
```

Слоты:

```text
perforateModel(const Perforation::PerforationParas*)
undoPerforation(int)
commandUndoModelPunch(command_model_punch*)
commandRedoModelPunch(command_model_punch*)
```

В логе Punch-попытки видны `PerforationShape createShape`,
`onModelPerforated`, `onPerforationError`. Это события уровня модели, но **не
подтверждение, что точка валидна**.

## 5. OSG и позиция модели

- `PhotonFrameBufferObject.scene` — `osg::Group*`.
- `ComputeBoundsVisitor` из `osg161-osg.dll`; constructor:
  `??0ComputeBoundsVisitor@osg@@QEAA@W4TraversalMode@NodeVisitor@1@@Z`
  с `TraversalMode = 2` (`TRAVERSE_ALL_CHILDREN`).
- `getBoundingBox`:
  `?getBoundingBox@ComputeBoundsVisitor@osg@@QEAAAEAV?$BoundingBoxImpl@VVec3f@osg@@@2@XZ`
  возвращает указатель на `BoundingBoxImpl<Vec3f>` (6 float: min xyz, max xyz).
- Для `asymmetric.stl` после импорта в PWS bounds:
  `min=(-12.25,-7.5,0)`, `max=(11.75,7.0,8)`.
- Корень сцены имеет 1 дочерний узел, у него ещё 1; рекурсивный обход через
  `getNumChildren/getChild` и `className` один раз уронил PWS. Безопасный
  проверенный путь — `osgbounds` по корню с корректным traversal mode.
- Матрица модели лежит в `osg_model_transform+0xf0` (16 double; в проверенном
  layout трансляция была `(-0.25,-0.25,0)`). `pw_geometry` применяет её к
  локальным вершинам; после Hollow полученные bounds совпали с `osgbounds`.
- Геометрия модели: BFS от transform по `osg_geode` до `osg_geometry`.
  `getVertexArray` возвращает `TemplateArray<Vec3f>`; `std::vector` вершин
  лежит в `+0x88` (begin) / `+0x90` (end), stride 12 байт.
  `getPrimitiveSetList` даёт список примитивов; для `DrawElementsUInt/UShort/UByte`
  читаются `getNumIndices`/`getDataPointer` и индексы. Поддержаны треугольники,
  strip и fan (режимы 4/5/6); прочие режимы попадают в `warnings`.
  В тестовом меше normal array отсутствовал, поэтому `face_normals`
  вычисляются из мировых треугольников.
- Соответствие `model_id` ↔ `osg_model_transform`: сортировка моделей по id ↔
  порядок BFS. Проверено на двух одинаковых solid-копиях и удалении id=2;
  для произвольных перестановок/сложных сцен порядок стоит дополнительно
  подтверждать.

### 5.1. Сценовые расширения

- **Delete:** `command_delete_selected_model` молча игнорируется, пока активен
  Punch-инструмент (`GizmoController+0x189=1`). Кнопка `Edit` сбрасывает
  `+0x189` в 0; после выбора одной модели по id/точному имени команда удаляет
  ровно её. Проверено: 2 модели → 1, меш оставшейся не изменился.
- **Scale:** `PlaceManager.currentPage=3`; `ScaleModelWindow.qmlScale` с
  свойствами `x/y/z` (текущие размеры, мм) и `uniformScale`. Методы
  `scaleX/Y/Z(value)` задают **абсолютные целевые размеры**, не множители.
  Для независимых осей bridge ставит `uniformScale=false` и вызывает каждый
  метод; проверено масштабирование (1.5×/0.8×) и обратное восстановление
  размеров.
- **Mirror:** `RightClickMenuPage.menuMgr.setPickType(1)`, затем
  `RightClickMenuPage.source = qrc:/qml/RenderComponent/RightClickMenuSubMirror.qml`.
  Объект `QmlMirror` имеет `xMirror/yMirror/zMirror` и флаги
  `xChecked/yChecked/zChecked` (toggle). Проверено: `xMirror()` реально
  изменил x-координаты вершин (`-12.25 → 11.75`), bounds остались прежними.
  `source` после операции не очищается: `setprop_addr` не умеет пустую строку;
  submenu остаётся загруженным, но скрыт (`menuMgr.visible=false`).
- **Hollow UI:** `QQuickRectangle_QML_494.currentIndex` — Filter Type
  (0=Number, 1=Volume, 2=None); `QQuickRectangle_QML_495.fillType` — Infill
  Structure (0=None, 1=BCC, 2=FCC). Для результата Hollow важен нативный
  `HollowPunchingWindow.latticeStructure`: `0=BCC` (default, с внутренней
  решёткой), `1=FCC`, `2=None` (чистый двухслойный меш, 494 вершины/980
  треугольников; `0` давал три части). При чтении панели native `0`
  соответствовал UI `fillType=1` (BCC); прямое присваивание `latticeStructure`
  не обновляло `fillType` (это отдельное UI-свойство), поэтому ориентироваться
  на нативный enum и фактическую геометрию. Bridge `pw_hollow` принимает
  `lattice_structure`; по умолчанию 0 (BCC), CS=10.0, SR=1.0.

## 6. Слайсинг и сохранение

- Рабочая последовательность: `pw_open` → `pw_support`/`pw_hollow` →
  `pw_slice`; `pw_slice` нажимает внутреннюю кнопку `Slice Plate`, при
  необходимости `SupportModelCheckWindow.ok()`, и ждёт в
  `application_Log.log` строку `LayerImageService: updated slicer`.
- `TaskHandlerRegistry: no handler registered for taskId: "TASK_PLATE_SLICE"` —
  встречается и в успешных проходах, не является причиной отказа.
- `pw_save_slice`: открывает нативный диалог PWS `Save to Disk`, путь
  записывается в Edit (id 1001), Save (id 1) через Win32-сообщения; это
  единственное место, где bridge работает с нативным диалогом. PWS сам
  выбирает имя по умолчанию; результат переносится в указанный путь.
- Проверено: файл `out/pws-slice-test/asymmetric_test.pp1m`, 155967 байт,
  UVtools PASS, SHA-256 до/после не изменился.

## 7. Камера вместо скриншота

- desktop screenshot не используется.
- `pw_screenshot` читает `PhotonFrameBufferObject.modelPrevImage` (800×600)
  после slice; до slice QImage пуст.
- Также доступны `prevSceneImage` (224×168), `prev2SceneImage` (336×252),
  `cloudPrevImage` (800×600), `prevSceneFileImage`.
- Реализация: C++ `grabimage <addr> <method> <path>` вызывает QImage-метод в
  GUI-потоке и сохраняет PNG через `QImage::save`.

## 8. События и модальные окна

- `pw_events(limit)` — хвост `application_Log.log` по событиям
  (`onModelPerforated`, `onPerforationError`, `TASK_*`, `PerforationShape`,
  `Punching Model`, `startCrashReport`, ...) и активные диалоги.
- `pw_launch()` — запускает PWS при отсутствии, ждёт появление
  `QGuiApplication`, возвращает `pws_started`; далее автоматически проходит
  `Scene File → Restore` и `Open Scene → Discard` (события в `events`).
- `pw_open` также использует этот запуск; при уже работающем PWS только
  подключается.
- `Dialog Scene File`: QML `ConfirmDialog` внутри главного окна, не top-level;
  распознаётся по видимости текста `Detected unexpected program exit…`.
- `Open Scene`: `OpenSceneDialog`; выбор `Discard`/`Add to printer list` и OK.
- `GlobalProgressBar` (`Punching Model`, `Undo Punching Model`, `Opening Slice
  File`) включён в `dialogs`/`pw_events`; `finishWork/doCancelProcessbar` его не
  снимают.
- `bridge.handle_recovery('restore')` ждёт `Open Scene` до 8 с; `_ensure_pws`
  дополнительно крутит цикл до 15 с, чтобы не терять отложенный диалог.

## 9. Что осталось выяснить

1. **Порядок model_id ↔ transform:** сопоставление по порядку проверено на
   двух solid-копиях и удалении; для сложных сцен с перестановками нужна
   дополнительная валидация (bounds/размер или найденное id-поле).
2. **MCP-интеграция:** новый сервер всё ещё не зарегистрирован в DSH-профиле
   (активен legacy UI-сервер); в `server.py` нет `__main__`/`mcp.run`.
3. **Выбор точки:** не любая точка на поверхности подходит для Punch даже на
   чистом PWS-Hollow (проверенная — `(-0.988533,3.706999,8.0)`; вторая
   `(-5.469415,5.220806,8.0)` не прошла); нужна проверка стенки/геометрии.
4. Диагностический UI-путь с ray-pick зависит от инициализации picker-камеры
   после mouse-события; для `pw_punch` он не нужен.

## 10. Опасные/исключённые вызовы

- `PerforationParas.getParas()` в `AppGlobal.perforateModel` — роняет PWS.
- Безфильтровый рекурсивный `osgtree` с `getNumChildren/getChild/className`
  ронял PWS; проверенный безопасный путь — BFS только по group-подобным
  классам с RTTI-проверкой (используется для `osg_model_transform` и
  `pw_geometry`), либо `osgbounds` на корень с traversal mode 2.
- `AppGlobal.slicePlate()` без UI-контекста — падал PWS.
- `FreeLibrary` без `quit` pipe-потока — падение PWS.
