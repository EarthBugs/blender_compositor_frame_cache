# Blender 5.2 LTS · 合成器帧缓存

**Compositor Frame Cache / 合成器帧缓存** 是面向 Blender 5.2 LTS 的多通道合成缓存节点。它可以在相机视图里混合当前视图层的实时效果和其他层的缓存通道，并把逐帧缓存打包进 `.blend`。作者为 **地球虫子（EarthBugs）**。[哔哩哔哩主页](https://space.bilibili.com/4708292) · [GitHub 项目仓库](https://github.com/EarthBugs/blender_compositor_frame_cache) · [ArtStation 主页](https://www.artstation.com/earthbugs) · 小红书 @地球虫子

本页提供安装、使用和 Python API。[插件行为思维导图](visualization/插件行为思维导图.md) 展示各模式及共用功能。接手开发从 [v1.3.13 接手指南](agent/缓存节点设计_v1.3.13.md) 开始，按任务查源码入口和回归脚本。

## 安装和使用

1. 在 Blender 5.2 LTS 的 **偏好设置 → 获取扩展** 右上菜单选择 **从磁盘安装**，选中下载的 `compositor_frame_cache-版本号.zip` 并启用。若此前安装的是 ID `compositor_volume_cache`，先停用旧扩展，再启用新扩展。若有其他 Blender 实例仍在运行，请重启这些实例以加载更新。
2. 在合成器按 **Shift+A**，选择 **Compositor Frame Cache / 合成器帧缓存**。节点顶部左侧选择回放模式，右侧 **加减通道** 下的 **＋** 增加一组输入和输出，**−** 移除末尾一组及其连线。增减通道都会清除此节点已有的缓存帧。节点可放在可编辑的嵌套组中。
3. 将所需的上游输出接到缓存输入，再将对应输出接回下游。所连套接字决定通道名和类型。节点默认 **Bypass / 旁路**，可直接观察与原连线相同的结果。此时 **刷新缓存** 和 **缓存工程帧范围内的帧** 两个按钮置灰。
4. 选择 **Live / 实时缓存** 自动缓存当前帧，或选择 **Manual Cache / 手动缓存** 后在需要的帧点 **Refresh Cache / 刷新缓存**。手动按钮在独立 Blender 进程捕获点击时的帧，期间继续播放已有缓存，捕获成功后把完整结果打包回工程。展开节点后，点击输出插口下方第一行的眼睛按钮，可以显示或折叠节点上方的缩略图。多通道默认预览第一个有图像的输出，标题显示缓存源帧。Bypass 使用 Blender 已求值的原生直通预览。
5. 节点底部第一组依次是 **缓存工程帧范围内的帧**、**清除本节点**、**清除全部**，下方单独一组是 **显示已缓存帧**。这四个按钮均带图标。点 **显示已缓存帧** 会选中该节点。当前窗口已有时间线时会提示查看。同一场景的时间线在另一个 Blender 窗口时，Windows 会尝试把它调到前台。找不到时间线时会打开单独的浮动时间线。帧标尺下的青色条显示所选节点的已缓存帧。时间线与曲线编辑器的 **视图 → 缓存 → 显示合成器缓存帧** 和插件偏好共用开关。
6. 需要预先缓存整个镜头时，点击状态提示下方的 **缓存工程帧范围内的帧**。插件先为当前工程创建临时副本，再用独立 Blender 进程按起始帧、结束帧和步长，只补缺帧和过期帧。已有有效全幅缓存且已连接通道齐全的帧直接跳过。要强制重算当前一帧，用 **刷新缓存**。节点显示进度，按 Esc 或点击 **取消缓存** 即可中止。后台渲染不移动编辑窗口的时间线。取消、容量不足或捕获失败时，已写回的帧会保留。缓存期间如修改上游输入，请重新开始，以免继续使用旧副本。
7. 保存 `.blend`。手动缓存与普通离线 Live 的打包帧随工程保存。跟随视口的图像和常驻预览帧保留在本次 Blender 会话中。

已有通用节点及其连线和打包帧仍可直接使用。从 v1.1.0 升级时，旧版通用节点的 **Live** 对应 **Bypass**，旧版 **Cache** 对应 **Manual Cache**，原定格画面在其实际捕获帧下保留。v1.2.6 打开含专用 **Volume Cache / 体积缓存** 的旧工程时，会将可编辑的旧节点迁移为 **Manual Cache** 模式的通用节点。原接线、Frame、捕获帧和打包图会一并保留。旧节点没有缓存时，迁移后按通用 Manual 的缺图规则显示。保存 `.blend` 后才会把转换写入文件。只读链接组可继续回放；若要迁移链接组，到它所属的库工程中打开并保存。

已有的 1.2.0 缓存随工程保留。旧打包图与已知输入尺寸不同时，节点在回放时恢复尺寸。用 1.2.0 保存的旧档实测，关闭源层后，35 × 23 的缓存 EXR 仍可按 75 × 50 输出。

### 教程示例：电视播放另一台摄像机的画面

[教程工程](tutorial/proj/blender/cache_tutorio_v01.blend) 中，`in_tv` 的 `Camera.001` 拍摄信号，`main` 的相机拍复古监控台。打开 Layout 工作区，右上是主相机预览，右下是 `main · 电视合成`。

`in_tv` 的 **Render Layers → Image** 经 **Compositor Frame Cache** 接到 **Map UV**。玻璃材质里的 **UV Map** 节点点名读取 `TV Screen`，用这套 UV 指定屏幕上每一点对应信号里的位置。要编辑电视取图，在电视模型的 **物体数据属性 → UV Maps** 选中 `TV Screen`，退出编辑模式后等屏面定位缓存更新。`main · 屏面定位` 与主场景共用相机和模型，用低采样 EEVEE 生成 `TV Screen UV` 通道，再由第二个 **Compositor Frame Cache** 提供给合成器。`电视屏面 · UV 与圆角遮罩` 读取坐标和屏幕覆盖范围，交给 **Map UV**。最后 **Alpha Over** 把映射后的画面叠到 `main` 的 **Image** 上。原信号是 16:9，屏幕取中间区域来保留物体比例。 [自定义渲染通道](https://docs.blender.org/manual/en/5.2/render/layers/passes.html) · [Map UV](https://docs.blender.org/manual/en/latest/compositing/types/transform/map_uv.html)

两个缓存都设为 **Live**，信号用 50% 分辨率，屏面定位用 75%。演示时先把 `Camera.001` 的焦距从 80 mm 改到 108 mm，回到 `main` 看电视更新。再把**信号**缓存切为 **Manual Cache**，点一次 **刷新缓存**，改变取景，观察画面定格，直到下一次手动刷新。正式输出需要保留定格时，勾选信号节点的 **正式渲染时定格帧**。工程的正式合成设为 CPU，以便读取跨场景通道。`in_tv` 的树林环境来自项目已有的外部 HDRI，移到别的电脑时需一并带上或打包。

Blender 5.2 的 **Cycles** 视口原生只向合成器提供 `Combined` 主画面（`Render Layers` 的 `Image`）和这张图的 `Alpha`。`Depth`、`Normal`、`UV` 和自定义 AOV 等额外通道即使显示插口，在视口里也没有可用的通道数据。加一个视图层也会沿用 `main` 的 Cycles 引擎。教程单独用 `main · 屏面定位` 的低采样 EEVEE 渲染屏面位置，再由缓存把这张数据图交给 `main` 的视口合成器。只做 **F12** 出图时，可以在 `main` 的视图层启用同名 `TV Screen UV` AOV，直接从 `main` 的 `Render Layers` 读取。 [Render Layers 文档](https://docs.blender.org/manual/ja/5.2/compositing/types/input/scene/render_layers.html)

如果视图层已启用 `TV Screen UV`，节点却没显示这个插口，选中主场景的 `Render Layers`，在节点编辑器里按 **Ctrl+H** 显示隐藏的插口。也可以直接把主场景的 AOV 接到缓存节点，把主画面的 `Image` 保持直连。手动刷新会额外渲染源视图层，沿用该层已启用的通道设置，只把接入缓存的通道保存下来。主相机或电视屏面变动后，手动缓存需要重新刷新。

相机视口需使用渲染预览，并将视口合成器设为 **Camera**。做完直连渲染对照后，把 `Map UV` 的 **Image** 接回信号缓存，**UV** 接回读取定位缓存的组，才能在视口同时拿到跨场景信号和屏面位置。修改主相机或屏面几何后，等定位缓存更新，信号会重新贴合圆角。教程现有接线在正式渲染时可直接读取两路源场景的 `Render Layers`。即使绕过两个缓存节点，在 `main` 按 **F12**，等采样和合成完成后也能看到电视画面。若渲染窗口还显示 `ViewLayer`，从右上方的层下拉菜单选 **Composite**。它在 `Combined` 等通道选项的左边。

编辑「电视画面」时，主场景会在同一帧继续显示旧缓存。开启 **Live** 信号缓存的 **常驻离屏实时渲染器** 后，有了低采样结果就换上，再随采样更新。关闭常驻时，由独立 Blender 进程渲染完整的新帧，成功后电视才换图。可以在第二个窗口编辑「电视画面」，同时在主窗口看电视更新。

## 刷新行为

自动 Live 刷新只捕获有接线、且输出被合成链路或可见节点预览使用的通道。只改下游接线时，当前帧也会补算新用到的通道。Image 和 Alpha 只在当前合成视口都由 Cycles 提供同场景、同视图层画面，且通道只用于主合成时直通。使用手动快照的分支复用已存图像，仍需原通道的其他分支照常捕获。

- **Live** 默认启用 **松开鼠标时刷新 / Refresh on Mouse Up**。按 `G`、`R` 或 `S` 进入变换后，等确认动作结束再刷新。Windows 上，拖动时间线、属性控件或着色器数值时等松手再刷新。即使编辑窗口显示的是另一个源场景，等待规则也一样。关闭该选项后，拖动中也可更新。**跟随视口缩放 / Follow Viewport Zoom** 默认关闭。开启后，缩放、平移、旋转自由视图和调整窗口尺寸会按新的视口投影与渲染范围采样，再乘节点的缓存分辨率。相机框外的可见范围也会采样。相机启用 Passepartout，且不透明度为 1 时，EEVEE 和 Cycles 都只渲染框内与视口相交的部分。显式渲染区域会进一步限制采样。相互冲突的视口或无法确认的图域沿用常规画幅。
- **常驻离屏实时渲染器** 位于 **跟随视口缩放** 下方，默认关闭。点击后查看预计额外显存和当前可用显存，点一次「确定」启用独立 Blender 进程。重开工程或撤销、重做后，已开启的设置会显示暂停。把合成场景的 3D 视口从其他模式切到 **渲染预览** 时，视口合成设为 **Always**，或设为 **Camera** 且正在看摄像机画面，就会自动恢复常驻渲染。也可以点击复选框确认恢复，按住 Shift 点击可关闭。EEVEE 和 Cycles 使用源场景的 **采样 → 视图** 设置。Cycles 的视图最大采样设为 0（无限）时，每帧最多采样 16 次。关闭常驻时，界面的 Live 刷新每批用独立进程捕获，采用源场景的 **采样 → 渲染** 设置，完成后一次换图。显存不足时可降低缓存分辨率。常驻预览支持直接或经过透明连线接入同一源视图层的通道。
- 常驻渲染先显示少量采样的预览，再随渲染更新到设定质量。只有完成的帧会进入时间线缓存，拖回同一帧可立即回放。修改上游、视口投影或缓存分辨率后重新计算。预览帧共用工程缓存容量。插件把运行中的显存查询放在后台，Cycles 常驻报错时可点 **刷新缓存** 重新请求后台渲染。
- **Manual Cache** 找不到当前帧时选距离最近的已存帧，距离相同取较早帧。节点会同时显示当前帧和实际输出帧，例如「当前10F，输出已缓存的40F」。串联的下游 Live 可使用这张图生成自己的当前帧缓存，并在时间线如实显示该帧。节点从未缓存或被清空时，颜色输出品红，标量和三维向量输出零。
- 缓存开始计算时，3D 视口左上角显示「正在计算合成器缓存…」，计算结束后消失。节点的运行状态按可用宽度换行，每条最多三行，余下文字用省略号表示。窄节点会把操作按钮纵向排列，必要时缩短文字并保留图标。鼠标悬停可查看缓存动画和清理缓存等操作的说明，简体和繁体中文界面会显示对应译文。
- 同一个合成器编辑区的一次重绘中，各缓存节点共用来源与依赖分析。改线后下一次重绘即按新接线显示，当前帧状态和分辨率设置仍即时读取。
- **缓存分辨率比例** 可拖动或键入，范围是 1–100%。只接一个渲染层，或各输入场景的出图宽高相同时，节点显示一个共用比例。比较宽高时会先乘各场景的渲染百分比。共用比例在共享上游场景和视图层的节点间联动。松手刷新、跟随视口和常驻渲染也按共享来源联动。
- **分辨率 (输入的渲染层分辨率不一致)** 在输入场景出图尺寸不同时出现。展开后，每个场景各有一个缓存比例，该场景的所有输入层共用它。此时主比例隐藏并暂停生效。改接线、修改出图尺寸或渲染百分比后，节点会自动切换控件，两套设置分别保存。手动缓存要点 **刷新缓存** 才会按新设置换图。
- **保持场景原分辨率** 按渲染层设置，当前合成视图层除外。默认不勾选，沿用 Blender 跨场景 Render Layers 的行为，用外部场景的摄像机按合成场景的出图尺寸和像素宽高比重新取景。勾选后用该层所属场景的出图尺寸和像素宽高比。引用同一场景和视图层的其他分辨率折叠菜单也会显示这项设置。旁路和正式渲染中的 Live 直通原始输入。
- 例如合成场景为 1920 × 1080，外部场景为 1080 × 1080，两边渲染百分比均为 100%。把外部场景的缓存比例设为 50%，不勾选时该层存为 960 × 540，回放时先恢复到 1920 × 1080。勾选后存为 540 × 540，先恢复到 1080 × 1080。上游显式裁切、缩放或独立图像输出保留自己的画幅。捕获会隔离原合成树的 File Output。界面里的普通 Live 刷新和 Manual 刷新按钮从子进程导入打包帧。同步 Python 捕获中的额外渲染会更新 Blender 的 **Render Result**。
- 关闭「跟随视口缩放」时，滚轮只调整回放画幅。能确认整幅相机来源的通道通常按 **Render Size / Fit** 对齐，同场景中经过逐像素计算的全幅通道按 **Render Size / Stretch** 对齐。若所有有效下游分支已有 **Render Size** 的 Scale，就沿用外接节点。旁路 Scale 后缓存自动对齐。上游显式缩放、局部裁切和独立图像按各自图域回放。
- 单视图渲染支持 RGBA、浮点标量和三维向量，包括自定义 AOV 以及合成处理后的这些类型。持久数据使用打包的 32 位浮点 OpenEXR。四维运动向量超出普通捕获范围。如果同一个共享节点组中的缓存依赖不同实例的外部输入，需要将组改成单用户副本，以便各自写入。
- 每个缓存节点各自记录已缓存帧、图像引用和回放状态。两个节点可引用同一张图。手动节点点 **刷新缓存** 后，等新图生成成功，再把本节点的当前帧记录改为引用新图。另一节点仍可回放原图。刷新或 **清除本节点** 释放最后一处引用时，插件会自动回收自己创建的图像。其他已存帧、视口预览或普通 Image 节点仍引用的图像会保留。
- 同一批捕获可以共用上游渲染。多个节点读取同一个合成输出，且帧、采样设置、通道类型和实际输入一致时，也可以共用一次合成计算和一份打包 EXR。分批刷新时，插件不会仅凭接线相同就去另一个节点查找现成帧。文件内默认共用 **1 GiB** 缓存容量，可在插件偏好里按 MiB 调整。同一份打包数据只计一次，超限时按写入次序清理旧帧，每次移除该帧的全部通道。新安装默认关闭 **Debug Log / 调试日志**，从偏好设置可打开日志文件夹。系统临时目录中的 `blender-compositor-cache.log` 及其轮转备份各限制约 2 MiB。日志会记录更换缓存图像前后的节点、通道和图像引用，也会标记撤销或重做时恢复到哪个节点。闪退后可按进程号查看最后一条开始记录对应的操作。

## 正式渲染

使用 **F12** / **Ctrl+F12**，或在 **渲染** 菜单选择 **使用缓存渲染图像** / **使用缓存渲染动画**。手动缓存的 **正式渲染时定格帧 / Freeze Frames in Final Render** 默认不勾选。未勾选时，F12 按当前帧、Ctrl+F12 按工程帧范围和步长渲染，已有且有效的全分辨率缓存可直接复用。勾选后按最近的手动存帧合成。只有一帧时，整段动画使用这一帧。定格锁定的是源帧号。若快照分辨率不足或画幅发生变化，插件会按当前工程在各源帧的状态与工程分辨率重渲，再回到原先的出图帧。已存第 20、60 帧时，第 55 帧会用第 60 帧的内容。高清结果可纳入预算时会保留，超出预算时只供本次正式渲染使用。准备失败时保留旧缓存并报告错误。使用临时高清帧时，请等渲染结束后再保存工程；界面未锁定时，中途保存可能把临时图写入 `.blend`。

勾选定格帧并使用缓存渲染动画时，合成器按正在渲染的帧号选择最近的手动存帧，距离相同取较早帧。这样在动画逐帧跨过两个缓存帧的中点时，会在对应帧切换画面。动画完成或取消后恢复日常缓存回放。

**正式渲染自动跳层。** F12 和 Ctrl+F12 会检查最终合成输出和 File Output 的每条使用路径，包括嵌套组。一个视图层的全部使用路径都由正式可用的手动缓存覆盖时，插件可以跳过该层。只要还有一条路径需要原始通道，就保留原层。普通动画任务只跳过整个范围内都无原生依赖的层。结束或取消后恢复原设置。

在 **输出属性 → 后期处理** 下方的 **合成器帧缓存** 栏目，或在插件偏好设置中开启 **渲染动画时先逐渲染层渲染再合成**。两处共用同一个开关，默认关闭。Ctrl+F12 会先按源场景、渲染层和所需通道连续渲染，再按原接线逐帧合成。已由手动缓存满足的路径会跳过，通道变化或帧段中断时另起任务。F12 只处理当前帧。EEVEE 在同一动画任务内复用场景数据。Cycles 连续渲染时临时开启持久数据，完成、取消或失败后恢复原设置。

中间结果是未压缩的 32 位浮点 EXR，写入系统临时目录。复杂场景和多层合成可能受益。简单场景、频繁变形、高分辨率、多通道或慢速磁盘也可能使渲染变慢。临时空间不足时请关闭开关。需要原始 Render Result、多视图或最终多层 EXR 时，请使用普通渲染。

Blender 5.2 的 GPU 合成可能在读取另一个场景的 Render Layers 通道时崩溃。使用插件入口正式渲染时，遇到这类跨场景依赖，本次正式合成临时用 CPU。渲染引擎继续使用工程原有的设备设置，保存工程时仍保存原先的合成设备。渲染结束或取消后恢复原设置。

这项优化适用于 EEVEE 和 Cycles。合成器的多层 EXR File Output 按各输入追踪；场景直接输出原始多层 EXR 或启用 Cache Result 时保留原始层。跳过层的原始通道在本次 Render Result 中不可用。如果要检查这些通道，或第三方脚本需要读取它们，可从 Blender 原生「渲染图像」入口渲染。

**实体视图中的 Live。** 同一场景打开的 3D 视口全是实体或线框时，编辑参数、播放和拖动时间线只记录失效，暂停自动捕获。切回材质预览或渲染预览时只检查当前帧，有有效缓存就直接回放。同一场景另有预览视口，或工作区只打开合成器等编辑器时，Live 仍按原设置工作。手动点击刷新与正式渲染随时可用。

正式渲染开始前，插件暂停预览进程。正式渲染与手动缓存捕获时，Live 节点一律直通原上游。场景合成输出、File Output 和逐层渲染再合成均使用这条规则。切换到 Manual 时，节点丢弃所有 Live 帧，并恢复原有的手动缓存历史。旧版以 Live 模式保存的缓存按 Live 历史迁移。

## Python API

在 Blender 主线程中调用。以下模块名对应默认 **User Default** 扩展仓库。如果安装在其他仓库，将 `user_default` 换成该仓库的模块名。原先导入 `compositor_volume_cache` 的脚本需改用 `compositor_frame_cache`。通用节点的函数名及 Blender 节点类型 ID 沿用原名。

```python
import bpy
from bl_ext.user_default.compositor_frame_cache import (
    migrate_pass_cache,
    get_cache_node_info,
    refresh_pass_cache,
    set_pass_cache_mode,
)
from bl_ext.user_default.compositor_frame_cache.capture import render_final
from bl_ext.user_default.compositor_frame_cache.bake import bake_animation

tree = bpy.context.scene.compositing_node_group
source = next(node for node in tree.nodes if node.bl_idname == "CompositorNodeRLayers")
port = next(s for s in source.outputs if s.enabled and len(s.links) == 1)
cache = migrate_pass_cache(tree, [port])
set_pass_cache_mode(cache, "MANUAL")
result = get_cache_node_info(cache)  # 通过 Blender MCP 返回节点参数和文档入口
images = refresh_pass_cache(cache)
# set_pass_cache_mode(cache, "LIVE")  # 自动缓存
# set_pass_cache_mode(cache, "BYPASS")  # 直通
# render_final(animation=False, write_still=True)
# frames = bake_animation(cache, scene=bpy.context.scene)
```

- `insert_pass_cache(tree, connections)` 接收一组现有连线的 `(source_socket, target_socket)`，返回新节点。可用于有多个下游分支的输出，只替换明确指定的连线。
- `get_cache_node_info()` 返回当前界面语言下的偏好设置使用说明。传入节点调用 `get_cache_node_info(cache)` 时，返回字典中的 `usage` 是同一段文字，另含节点名、类型、当前设置及说明，在 `python_api` 字段给出实际模块名、README 路径和章节。使用 Blender MCP 时，添加节点后或读取已有节点时赋值 `result = get_cache_node_info(cache)`，MCP 即可一起返回设置和文档入口。
- `cache.resolution_percent` 控制主比例。`cache.freeze_render_frames` 为正式渲染定格开关，与兼容旧脚本的 `cache.auto_fill_render_frames` 互为反值。输入尺寸不同时，使用 `scene.compositor_cache_split_percent` 和 `view_layer.compositor_cache_keep_resolution`。旧版选定的共同基准场景不再参与新捕获。
- `migrate_pass_cache(tree, source_sockets)` 在每个输出各有一条连线时自动插入缓存。已经接到同一缓存节点时，返回已有节点。
- `refresh_pass_cache(cache, *, scene=None)` 捕获所在合成场景的当前帧并返回已打包图像字典。直连渲染通道沿用源套接字 `identifier`。处理后的输出或重复键使用缓存通道标识。参数或渲染无效会抛出异常，并保留先前结果。
- `bake.bake_animation(cache, *, scene=None, should_cancel=None)` 是同步脚本接口，在主线程缓存场景渲染范围，返回本次实际写入的帧号元组。界面上的帧范围按钮使用独立进程。整段都已有效时返回 `()`。可传入无参回调，在帧间返回 `True` 以提前结束。某帧捕获失败时，`bake.BakeError.frame` 给出失败帧，`.completed` 给出已经完成的帧。
- `render_final(animation=False, write_still=False, invoke=False, use_viewport=False)` 先准备 Manual 高清缓存，再调用 Blender 的正式渲染。它使用当前合成场景。脚本也可用 `capture.prepare_final(scene)` 检查和生成高清缓存。
- `add_cache_channel(cache, socket_type=None, *, name=None)` 返回新输入套接字。可指定初始类型 `"RGBA"`、`"VALUE"` 或 `"VECTOR"`。脚本手动接线后可调用 `sync_cache_channels(cache)` 立即同步，或在刷新时自动同步。 `remove_cache_channel(cache)` 移除末尾一组。
- 节点类型 ID 为 `CompositorNodeRenderPassCache`。旧脚本的 `insert_cache(tree, source_socket, target_socket)` 现在插入单通道 Manual 通用节点，`refresh_cache(cache, *, scene=None)` 刷新单通道节点并返回一个 `bpy.types.Image`。多通道使用 `insert_pass_cache` 和 `refresh_pass_cache`。
- `migration.migrate_volume_caches(*, tree=None, node_name=None)` 可显式迁移可编辑的旧 Volume Cache 节点，返回迁移生成的通用节点。`tree` 指定节点树，`node_name` 限定旧节点名。打开文件时插件会自动调用迁移。

## 构建和验证

在源码项目根目录打开一个独立 PowerShell 会话。先用 Blender 自带的 Python 运行基础回归。下列命令为测试设独立的临时目录和配置。

~~~powershell
$blender = 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
$probe = (New-Item -ItemType Directory -Path (Join-Path $env:TEMP ('cache-qa-' + [guid]::NewGuid()))).FullName
$env:TEMP = $env:TMP = $env:TMPDIR = $probe
$env:BLENDER_USER_RESOURCES = Join-Path $probe 'profile'
$env:BLENDER_USER_CONFIG = Join-Path $env:BLENDER_USER_RESOURCES 'config'
$env:BLENDER_USER_EXTENSIONS = Join-Path $env:BLENDER_USER_RESOURCES 'extensions'
foreach ($script in @('verify_cache.py', 'verify_pass_cache.py')) {
    & $blender --factory-startup -b --disable-autoexec --python-exit-code 1 --python "agent\$script"
    if ($LASTEXITCODE -ne 0) { throw "Failed: $script" }
}
~~~

末尾分别出现 **VOLUME_CACHE_TESTS_PASSED** 和 **RENDER_PASS_CACHE_TESTS_PASSED** 即通过。其余回归按顶部接手指南选择。正式跳层和分段动画分别用下面的命令覆盖 Cycles。省略脚本参数时运行 EEVEE。

~~~powershell
& $blender --factory-startup -b --disable-autoexec --python-exit-code 1 --python agent\verify_final_layer_skip.py -- --test-render-cycles
& $blender --factory-startup -b --disable-autoexec --python-exit-code 1 --python agent\verify_batch_segments.py -- --test-cycles
~~~

需要实际 F12 或鼠标交互时，用独立桌面启动。脚本会检查显示器条件并打印日志目录。核对脚本的成功标记，F12 用例最后应看到 **CTRL_F12_GUI_AUTOFILL_RESPECTS_FRAME_STEP_AND_REUSES_EXACT_FRAMES**。

~~~powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File agent\Run-PrivateBlenderProof.ps1 -Script agent\verify_final_render_gui.py -Label f12 -TimeoutSeconds 45
~~~

旧 Volume Cache 迁移用例需要旧包生成的夹具。先在启用 v1.2.5 的隔离配置中运行一次，再在启用目标版本的另一套隔离配置中读回同一文件。

~~~powershell
$env:COMPOSITOR_FRAME_CACHE_TEST_MODULE = 'bl_ext.user_default.compositor_frame_cache'
$fixture = Join-Path $probe 'legacy-volume-fixture.blend'
& $blender -b --disable-autoexec --python-exit-code 1 --python agent\verify_volume_migration.py -- --create $fixture
& $blender -b --disable-autoexec --python-exit-code 1 --python agent\verify_volume_migration.py -- --verify $fixture
~~~

回归完成后，如需发布，从源码项目根目录运行以下命令。版本取自 manifest，各版本 ZIP 归档在项目根目录的 `release/`。

~~~powershell
& .\agent\build_extension.ps1 -Blender $blender
~~~

### 实拍回归记录

- 相机对齐回归对比了保留外接 Render Size Scale 和缓存直连两种接法。三档相机缩放包含平移，F12 输出的 3840 × 2880 浮点 EXR 逐像素一致。
- 内存和显存检查在独立 Blender 同时开启渲染视口和节点缩略图，重复 28 次手动刷新和 28 次 Live 材质编辑。稳定后始终只保留当前的一张打包图，删节点后缓存图和回放组均归零。进程工作集约 0.76–0.77 GiB，独立显存约 1.17–1.19 GiB。这些范围对应本次测试场景和操作。
