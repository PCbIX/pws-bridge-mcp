# PWS in-process bridge PoC

Native probe/bridge for Anycubic Photon Workshop 4.3.0 (Qt 6.10.2, x64).
It is injected into the PWS process, opens a named pipe, and works directly with
its objects and invokable methods — no screenshots or coordinate clicks.

## Working features

- list of loaded modules;
- QObject tree from `QCoreApplication` and `QGuiApplication::topLevelWindows()`;
- QMetaObject: signatures (argument/return types, argc, flags, absolute index);
- calls in the PWS GUI thread through a temporary `GWLP_WNDPROC` subclass +
  `SendMessageTimeoutW`; the original WndProc is restored;
- scalar arguments (`int`, `bool`, `float`, `double`) and `void/int/bool/pointer`
  return values;
- address-based calls and metadata reads for any QObject through `meta_addr`;
- `QString`/`QStringList`/`QVariant`, sufficient for
  `ImportFilesDialog.importModelFiles`;
- **file loading by the bridge itself** and retrieval of the model list on the plate.

Verified:

```text
models before: count 0
importvar <...asymmetric.stl>: ok, callResult -1
models: count 1, [{id:1, address:..., class:ModelData}]
```

That is, `importModelFiles(QVariant(QStringList))` really loads an STL through
the internal API; `ModelListDataModel.getAllModels()`/`getAllModelsIds()` return
the plate objects. `AppGlobal.loadModel(QStringList,bool)` answered in this state
but did not add the model — it cannot replace the working entry point without
further study.

## Running

```powershell
python tools\pws-probe\probe.py --out tools\pws-probe\pws-probe-snapshot.json
```

The controller finds `AnycubicPhotonWorkshop.exe`, injects `pws_probe.dll`,
captures the tree/metadata, sends `quit`, and unloads the DLL. PWS stays running.
The `call/*`, `models`, and `importvar` commands require a running PWS.

## Building

```powershell
zig c++ -target x86_64-windows-gnu -shared -O2 -std=c++17 -o pws_probe.dll pws_probe.cpp -lkernel32 -luser32
```

Use Zig (`zig c++ ...`) for the build; a system MSVC is not required.

## Pipe API

`\\.\pipe\pws_probe_<pid>`, line-based commands with JSON-line replies:

| command | result |
|---|---|
| `ping` | pid |
| `modules` | loaded modules |
| `tree` | QObject forest: id/parent/depth/address/class |
| `meta <id>` | QMetaObject of the node: methods/types/returnType/index, properties |
| `meta_addr <hex>` | same, by QObject address |
| `models` | models on the plate: count, `{id,address,class}` |
| `loadmodel <path> [bool]` | call `AppGlobal.loadModel` (not yet confirmed) |
| `importvar <path>` | working import through `ImportFilesDialog.importModelFiles(QVariant)` |
| `call0 <id> <method>` | call a method without arguments |
| `call <id> <method> [args...]` | call a method with scalar arguments |
| `qstring <text>`, `qlist <text>` | QString/QStringList ABI check |
| `hookid` | GUI-thread check |
| `vtables` | vtable-slot diagnostics |
| `quit` | stop the pipe thread and restore WndProc |

## Discovered entry points

- `AppGlobal`: 259 QMetaObject methods; `getmodelListDataModel/0`,
  `loadModel/2(QStringList,bool)`, `fixModelByIds/1(QList<int>)`,
  `layoutModelsAll/1`, `hollowModelWithFilter/1(const osg::HollowPara*)`,
  `supportModel/1(const osg::SupportPara*)`, `perforateModel/1(const PerforationParas*)`,
  `saveModel/2`, `setUISelect/1`, `setViewer/1`.
- `command_manager`: 54 methods; `command_punch_model/4`, `cmd...autosupport`,
  `command_delete_selected_model/0`, `undo/0`.
- `PhotonFrameBufferObject`: 87 own methods (offset 62), including
  `home/0`, `fitModelView/0`, `selAllNodes/0`, `setOrthoProject/1(bool)`,
  `yawRotate/1(double)`, `getOperationNums/0`.
- `ModelListDataModel`: 50 methods and 15 properties; `getAllModels/0 -> QList<ModelData*>`,
  `getAllModelsIds/0 -> QList<int>`, `getModelForId(int) -> ModelData*`,
  `getModelNameForId(int) -> QString`, `onSelectModelAll(bool)`.
- QML: `ImportFilesDialog.importModelFiles(QVariant)`, `FileMenu.importFiles/0`,
  `SlicedSettingPrinter.saveToDisk/0`, `SupportConfWindow`.

Important: Qt is built with `QT_NO_DATA_RELOCATION`; the parent metaobject must
be obtained through a getter in `superdata` (the direct pointer is null),
otherwise the absolute index is wrong and the call crashes in Qt6Quick. This is
fixed and verified.

## Plan for porting all tools

The reference is `dsh-solidcraft-helper/plugin/solidcraft_bridge.js`: the MCP
client connects to the live desktop application through a control channel and
invokes structured operations (`tools/list`, `tools/call`) instead of capturing
the screen. For PWS, this in-process bridge plays the role of the control channel;
an MCP server should be built on top of it with the same names and arguments as
the old `photon-workshop-mcp`.

Order:

1. scene tools: `pw_open`, `pw_clear_scene`, `pw_select`, `pw_status` (through
   `ModelListDataModel`/`ModelData`, without UIA);
2. `pw_orient` — reuse `orient.py`; `pw_rotate`, `pw_repair` — through
   `fixModelByIds` and internal transforms;
3. `pw_hollow`/Punch/`pw_support`/`pw_layout` — calls to
   `hollowModelWithFilter`, `perforateModel`, `supportModel`, `layoutModels*` with
   parametric structures;
4. `pw_slice`, `pw_save_slice`, `pw_check_slice` — internal slicer launch and
   validation through UVtools;
5. `pw_printer`, `pw_resins`, `pw_resin`, `pw_print_settings`, `pw_env` — data from
   PWS profiles/objects; old mouse/screenshot tools `pw_click`, `pw_keys`,
   `pw_screenshot` are not ported to the new server — that is UI automation, not API;
6. MCP server wrapper and end-to-end tests of every tool against PWS.

## Limitations

- The tree is read from the pipe thread; calls are already marshalled into the GUI thread.
- Simple types are supported; `QList<osg::Node*>`, `PerforationParas`, `SupportPara`,
  `UiModelInfo`, `LoadedMeshesList*`, `ModelData` fields, etc. still need to be connected.
- Addresses/indices are tied to the PWS process and Qt version; after a restart
  they must be obtained again. A PWS update may change the metadata.
- Injected code remains until `quit`/unload/restart; the controller tries to
  unload the DLL.
