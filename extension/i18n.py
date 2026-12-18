# SPDX-License-Identifier: GPL-3.0-or-later

"""Translations for the node editor. Render-pass identifiers stay in the node data."""

import bpy

CONTEXT = "Compositor Frame Cache"
KEEP_RESOLUTION_TIP = (
    "Enabled: render this layer using its scene's output dimensions and pixel aspect, then restore "
    "that size after sampling. Disabled: Blender renders the other scene's camera using the "
    "compositing scene's dimensions and pixel aspect. A different aspect ratio can change the framing"
)

# English is the source locale. Each pair is Simplified and Traditional Chinese.
_CHINESE = {
    "Resident Offscreen Renderer": ("常驻离屏实时渲染器", "常駐離螢幕即時算繪器"),
    "Paused. Switch to a rendered compositor view or click to resume": (
        "已暂停。切到渲染合成视口或点击确认恢复", "已暫停。切到算繪合成視埠或點擊確認恢復",
    ),
    "Keep the real-time renderer running in the background to avoid loading and unloading it. If you save and reopen the project with this option enabled, start it again manually": (
        "后台常驻实时渲染器，免去加载/卸载渲染器的耗时。若在打开开关情况下保存并关闭再打开工程，需手动开启本功能",
        "讓即時算繪器常駐背景，省去載入與卸載時間。開啟時儲存並重新開啟專案後，需手動啟動此功能",
    ),
    "Estimated additional VRAM: {amount} MiB": ("预计额外显存：{amount} MiB", "預計額外顯示記憶體：{amount} MiB"),
    "Currently available VRAM: {amount}": ("当前可用显存：{amount}", "目前可用顯示記憶體：{amount}"),
    "Unavailable": ("无法读取", "無法讀取"),
    "Available VRAM is too low. Reduce the cache resolution to use resident preview.": (
        "可用显存不足，请降低缓存分辨率后再使用常驻预览。", "可用顯示記憶體不足，請降低快取解析度後再使用常駐預覽。",
    ),
    "Available VRAM cannot be verified. Resident GPU preview is disabled.": (
        "无法核实可用显存，常驻 GPU 预览已停用。", "無法核實可用顯示記憶體，常駐 GPU 預覽已停用。",
    ),
    "Preview settings changed. Open the confirmation again to see the current VRAM estimate.": (
        "预览设置已变化，请重新打开确认窗口查看当前显存估算。",
        "預覽設定已變更，請重新開啟確認視窗查看目前的顯示記憶體估算。",
    ),
    "Resident preview requires supported Render Layers channels from one source view layer.": (
        "常驻预览需要来自同一源视图层的受支持渲染通道。", "常駐預覽需要來自同一來源視圖層的受支援算繪通道。",
    ),
    "No additional channels need a resident render": (
        "当前没有需要额外渲染的常驻通道", "目前沒有需要額外算繪的常駐通道",
    ),
    "The resident preview process did not finish.": (
        "常驻预览进程未完成。", "常駐預覽程序未完成。",
    ),
    "Rendering live preview for frame {frame}": ("正在预览第 {frame} 帧", "正在預覽第 {frame} 個影格"),
    "Configure a Cycles compute device before using resident GPU preview.": (
        "使用常驻 GPU 预览前，请先配置 Cycles 计算设备。", "使用常駐 GPU 預覽前，請先設定 Cycles 運算裝置。",
    ),
    "EEVEE resident preview requires an isolated Windows desktop.": (
        "EEVEE 常驻预览需要独立的 Windows 桌面。", "EEVEE 常駐預覽需要獨立的 Windows 桌面。",
    ),
    "Resident preview requires a camera and a full render frame.": (
        "此常驻预览需要有效的相机和完整的渲染画幅。", "此常駐預覽需要有效的相機和完整的算繪畫幅。",
    ),
    "The cache resolution is outside the resident preview limits.": (
        "缓存尺寸超过常驻预览支持的范围。", "快取尺寸超出常駐預覽支援的範圍。",
    ),
    "Not enough temporary disk space for the preview copy.": (
        "临时磁盘空间不足，无法创建预览副本。", "暫存磁碟空間不足，無法建立預覽副本。",
    ),
    "Could not create the isolated preview copy.": (
        "无法创建独立预览副本。", "無法建立獨立預覽副本。",
    ),
    "Could not open the isolated preview copy": (
        "无法打开独立预览副本", "無法開啟獨立預覽副本",
    ),
    "The configured Cycles GPU is unavailable in the preview process": (
        "预览进程无法使用已配置的 Cycles GPU", "預覽程序無法使用已設定的 Cycles GPU",
    ),
    "The preview process returned an unexpected channel size": (
        "预览进程返回的通道尺寸与预期不符", "預覽程序傳回的通道尺寸與預期不符",
    ),
    "Unexpected Cycles preview dimensions": (
        "Cycles 预览尺寸与预期不符", "Cycles 預覽尺寸與預期不符",
    ),
    "The captured pass did not match the viewport crop": (
        "捕获的通道尺寸与视口渲染范围不符", "擷取的通道尺寸與視窗算繪範圍不符",
    ),
    "Render Each View Layer Before Compositing the Animation": (
        "渲染动画时先逐渲染层渲染再合成",
        "算繪動畫時先逐層算繪再合成",
    ),
    "Render all required frames of each view layer in sequence, then composite frame by frame. This reduces scene and layer switches and reuses render data.\nThis can speed up animations with multiple scenes or view layers, long setup times or mostly static objects.\nIt may slow down single frames, simple scenes, fast renders, scenes with extensive geometry changes, high resolutions, many passes or slow disk I/O.\nIntermediate renders require extra temporary disk space.": (
        "先连续渲染每个视图层所需的全部帧，再逐帧合成。通过减少场景和视图层切换，复用渲染数据，提高动画渲染效率。\n开启后，以下情况应该会提升渲染速度：多个场景或视图层参与合成、渲染前的数据准备耗时较长的复杂场景、大部分物体保持静止的场景。\n开启后，以下情况可能降低渲染速度：单帧渲染、场景简单或每帧渲染耗时很短、大量物体的几何形状随帧变化、输出分辨率较高、参与合成的通道较多或磁盘读写速度较慢。\n此功能需要额外的临时磁盘空间，用于存储各视图层的中间渲染结果。",
        "先連續算繪各視圖層所需的全部影格，再逐格合成，減少場景和視圖層切換並重用算繪資料。\n多場景、多視圖層、準備時間較長或大多數物件靜止時可能加速。\n單格、簡單場景、算繪時間短、幾何變化大、解析度高、通道多或磁碟較慢時可能減速。\n各層中間結果需要額外的暫存磁碟空間。",
    ),
    "Not enough temporary disk space. Turn off Render Each View Layer Before Compositing the Animation and try again.": (
        "临时磁盘空间不足，请关闭「渲染动画时先逐渲染层渲染再合成」后重试。",
        "暫存磁碟空間不足，請關閉「算繪動畫時先逐層算繪再合成」後重試。",
    ),
    "The render uses a feature that requires native layer rendering. Turn off Render Each View Layer Before Compositing the Animation.": (
        "当前出图设置依赖原生视图层渲染，请关闭「渲染动画时先逐渲染层渲染再合成」。",
        "目前出圖設定依賴原生視圖層算繪，請關閉「算繪動畫時先逐層算繪再合成」。",
    ),
    "Turn off Render Each View Layer Before Compositing the Animation when rendering with a local viewport camera.": (
        "使用视口局部相机出图时，请关闭「渲染动画时先逐渲染层渲染再合成」。",
        "使用視口區域相機出圖時，請關閉「算繪動畫時先逐層算繪再合成」。",
    ),
    "Volume Cache": ("体积缓存", "體積快取"),
    "Compositor Frame Cache": ("合成器帧缓存", "合成器影格快取"),
    "Refresh Cache": ("刷新缓存", "重新整理快取"),
    "Cache Project Frame Range": (
        "缓存工程帧范围内的帧",
        "快取專案影格範圍內的影格",
    ),
    "Stop background caching and keep the frames already cached": (
        "停止后台缓存，保留已缓存的帧",
        "停止背景快取，保留已快取的影格",
    ),
    "Cancel Caching": (
        "取消缓存",
        "取消快取",
    ),
    "Refresh this node's cache over the project frame range, skipping frames with a valid cache": (
        "刷新本节点在工程帧范围内的缓存，刷新时跳过已缓存且仍有效的帧",
        "重新整理此節點在專案影格範圍內的快取，略過已有有效快取的影格",
    ),
    "Caching frame {frame}. Esc to cancel": (
        "正在缓存第 {frame} 帧。按 Esc 取消",
        "正在快取第 {frame} 影格。按 Esc 取消",
    ),
    "Another cache node is caching frames": (
        "其他缓存节点正在缓存",
        "其他快取節點正在快取",
    ),
    "Wait for the current caching job to finish": (
        "请等待当前缓存完成",
        "請等待目前的快取完成",
    ),
    "Refreshing manual cache…": ("正在后台刷新手动缓存…", "正在背景重新整理手動快取…"),
    "A manual cache refresh is already running": ("已有手动缓存正在刷新", "已有手動快取正在重新整理"),
    "The background cache process ended without a result": (
        "缓存后台进程结束，未返回图像", "快取背景程序已結束，沒有傳回影像",
    ),
    "The background process did not return all cache images": (
        "后台进程未返回全部缓存图像", "背景程序未傳回全部快取影像",
    ),
    "Cache connections or resolution changed during the refresh": (
        "刷新期间缓存连线或分辨率有变动", "重新整理期間快取連線或解析度有變動",
    ),
    "The project has changed. Click “Cache Project Frame Range” again.": (
        "本工程有变动，请重新点击「缓存工程帧范围内的帧」",
        "本專案有變動，請重新按「快取專案影格範圍內的影格」",
    ),
    "The animation cache and its upstream caches exceed the project cache size limit": (
        "动画缓存和它使用的上游缓存已超过工程缓存容量上限",
        "動畫快取與它使用的上游快取已超過專案快取容量上限",
    ),
    "Caching failed: {error}": (
        "缓存失败：{error}",
        "快取失敗：{error}",
    ),
    "Caching failed at frame {frame}: {error}": (
        "第 {frame} 帧缓存失败：{error}",
        "第 {frame} 影格快取失敗：{error}",
    ),
    "A completed animation cache frame is no longer valid": (
        "已缓存的动画帧已失效",
        "已快取的動畫影格已失效",
    ),
    "The animation frame range is empty": ("动画帧范围为空", "動畫影格範圍為空"),
    "Cached {completed} of {total} frames": (
        "已缓存 {completed}/{total} 帧",
        "已快取 {completed}/{total} 個影格",
    ),
    "Cached {completed} of {total} frames ({skipped} reused)": (
        "已缓存 {completed}/{total} 帧（复用 {skipped} 帧）",
        "已快取 {completed}/{total} 個影格（重用 {skipped} 個影格）",
    ),
    "Frame range already cached ({total}/{total})": ("全部 {total} 帧已有有效缓存", "全部 {total} 個影格已有有效快取"),
    "Caching cancelled. Kept {completed} of {total} frames": (
        "已取消缓存，保留 {completed}/{total} 帧",
        "已取消快取，保留 {completed}/{total} 個影格",
    ),
    "Capture multiple render passes or pass through the live inputs. See the add-on description for details.": (
        "捕获多个渲染通道，或直通实时输入。详情请查看插件描述。",
        "擷取多個算繪通道，或直通即時輸入。詳情請查看外掛說明。",
    ),
    "Refresh this node's cache for the current frame": (
        "刷新本节点在当前帧下的缓存", "重新整理此節點在目前影格的快取",
    ),
    "Playback": ("回放", "播放"),
    "Playback Mode": ("回放模式", "播放模式"),
    "Channels": ("加减通道", "增減通道"),
    "Live": ("实时缓存", "即時快取"),
    "Bypass": ("旁路", "旁路"),
    "Cache": ("缓存", "快取"),
    "Manual Cache": ("手动缓存", "手動快取"),
    "Refresh on Mouse Up": ("松开鼠标时刷新", "放開滑鼠時重新整理"),
    "Refresh on mouse release after scrubbing or editing cache inputs. Disable to refresh in real time while dragging or editing": (
        "拖动时间线或修改影响缓存的内容时，松开鼠标后刷新。关闭后在拖动/编辑过程中实时刷新",
        "拖曳時間軸或修改影響快取的內容時，放開滑鼠後重新整理。關閉後在拖曳或編輯時即時重新整理",
    ),
    "Follow Viewport Zoom": ("跟随视口缩放", "跟隨視窗縮放"),
    "Freeze Frames in Final Render": (
        "正式渲染时定格帧",
        "正式算繪時定格影格",
    ),
    "When enabled, composite with the nearest cached frame during final rendering. When disabled, render and composite the current frame, reusing its cache if valid and at final render resolution": (
        "若勾选，正式渲染时会使用就近的定格帧来合成；若不勾选，正式渲染时会使用当前帧的场景来渲染并合成，若当前帧缓存有效且分辨率符合正式渲染分辨率，则直接使用缓存来合成",
        "勾選後，正式算繪時使用最接近的快取影格合成。未勾選時，算繪並合成目前影格，若該影格快取有效且符合正式算繪解析度，則直接使用快取合成",
    ),
    "When enabled, render the cache using the zoomed viewport bounds and resolution. If camera passepartout opacity is 1, skip the area outside the camera frame. When disabled, use the active camera bounds and scene resolution, then resample to the viewport resolution for display in the viewport": (
        "勾选后以缩放后视口的范围和分辨率渲染缓存（若相机遮幅不透明度为1，则不渲染相机范围外的部分），不勾选则以活动摄像机范围和场景分辨率渲染缓存，并插值缩放至视口分辨率后输出到视口",
        "勾選後以縮放後視窗的範圍和解析度算繪快取（若攝影機遮幅不透明度為 1，則略過攝影機範圍外的部分），未勾選則以作用中攝影機範圍和場景解析度算繪快取，再以插值縮放至視窗解析度後輸出至視窗",
    ),
    "Pass each input straight through to its corresponding output": (
        "每个输出都直通它对应的输入通道",
        "每個輸出直接傳遞對應的輸入通道",
    ),
    "Refresh automatically when scrubbing the timeline, playing the animation or editing the project": (
        "拖动时间轴/播放动画/工程有变动时自动刷新缓存",
        "拖曳時間軸、播放動畫或修改專案時自動重新整理快取",
    ),
    "Output Preview": ("输出预览", "輸出預覽"),
    "Show the first output channel’s current image above the node": (
        "在节点上方显示当前第一个输出通道的图像",
        "在節點上方顯示目前第一個輸出通道的影像",
    ),
    "Frame {frame} · {channel}": ("第 {frame} 帧 · {channel}", "第 {frame} 影格 · {channel}"),
    "Frame {frame}": ("第 {frame} 帧", "第 {frame} 影格"),
    "Refresh only when you choose to do so": (
        "不自动刷新缓存，由你手动控制何时刷新",
        "不自動重新整理快取，由你手動控制何時重新整理",
    ),
    "Cache Budget (MiB)": ("缓存容量上限（MiB）", "快取容量上限（MiB）"),
    "Maximum cache size shared by all cache nodes in this file": (
        "此文件内所有缓存节点共用的缓存容量上限",
        "此檔案內所有快取節點共用的快取容量上限",
    ),
    "Show Compositor Cache Frames": ("显示合成器缓存帧", "顯示合成器快取影格"),
    "Show the selected cache node’s cached frames on the Timeline": (
        "在时间线窗口中显示当前选中的缓存节点中已缓存的帧",
        "在時間軸顯示目前所選快取節點已快取的影格",
    ),
    "Debug Log": ("调试日志", "除錯記錄"),
    "Write a bounded plain-text log of cache activity": (
        "用有大小上限的纯文本记录缓存操作", "以有大小上限的純文字記錄快取操作",
    ),
    "Open Log Folder": ("打开日志文件夹", "開啟記錄資料夾"),
    "Author: 地球虫子 (EarthBugs)": ("作者　地球虫子（EarthBugs）", "作者　地球虫子（EarthBugs）"),
    "Bilibili Homepage": ("哔哩哔哩主页", "嗶哩嗶哩首頁"),
    "GitHub Repository": ("GitHub 项目仓库", "GitHub 專案儲存庫"),
    "ArtStation (EarthBugs)": ("ArtStation 主页", "ArtStation 首頁"),
    "Xiaohongshu @地球虫子": ("小红书 @地球虫子", "小紅書 @地球虫子"),
    "Using Compositor Frame Cache": ("合成器帧缓存使用说明", "合成器影格快取使用說明"),
    "Clear This Node's Cache": ("清除此节点缓存", "清除此節點快取"),
    "Clear Node": ("清除本节点", "清除本節點"),
    "Clear All": ("清除全部", "清除全部"),
    "Frames": ("显示已缓存帧", "顯示快取影格"),
    "Delete all stored frames from this cache node": (
        "删除此节点保存的所有帧", "刪除此節點儲存的所有影格",
    ),
    "Clear All Node Caches": ("清除全部节点缓存", "清除全部節點快取"),
    "Delete stored frames from all compositor cache nodes in this project file": (
        "删除此工程文件内所有合成器缓存节点保存的帧",
        "刪除此專案檔內所有合成器快取節點儲存的影格",
    ),
    "Show Cached Frames": ("显示已缓存帧", "顯示已快取影格"),
    "Selecting a cache node shows its cached frames on the Timeline. Click to select this node and open a Timeline if needed": (
        "选中任意一个本插件的节点时，时间线上会显示它缓存了的帧；点击即选中此节点，若未打开时间线窗口，则自动打开一个",
        "選取任一快取節點可在時間軸顯示已快取的影格。按一下選取此節點，若未開啟時間軸則自動開啟",
    ),
    "Check the Timeline for cached frames": ("请查看时间线中的缓存帧", "請查看時間軸中的快取影格"),
    "Check the Timeline in the other window for cached frames": (
        "请查看另一窗口的时间线", "請查看另一個視窗的時間軸",
    ),
    "Opened a Timeline window for cached frames": ("已打开时间线窗口，请查看缓存帧", "已開啟時間軸視窗，請查看快取影格"),
    "Could not open a Timeline window": ("无法打开时间线窗口", "無法開啟時間軸視窗"),
    "Cache Resolution Scale": ("缓存分辨率比例", "快取解析度比例"),
    "Resolution": ("分辨率", "解析度"),
    "(Input render layers have different resolutions)": (
        "(输入的渲染层分辨率不一致)", "(輸入的算繪層解析度不一致)",
    ),
    "Keep Scene Resolution": ("保持场景原分辨率", "保持場景原解析度"),
    KEEP_RESOLUTION_TIP: (
        "勾选后，按该层所属场景的出图尺寸和像素宽高比取景，缓存回放时恢复到该尺寸。"
        "不勾选时，沿用 Blender 原生跨场景渲染规则，使用外部场景的摄像机，按当前合成场景的出图尺寸和像素宽高比重新取景。画幅比例不同时，画面范围可能改变",
        "勾選後，依該層所屬場景的輸出尺寸和像素長寬比取景，快取回放時恢復到該尺寸。"
        "未勾選時，沿用 Blender 原生跨場景算繪規則，使用外部場景的攝影機，依目前合成場景的輸出尺寸和像素長寬比重新取景。畫幅比例不同時，畫面範圍可能改變",
    ),
    "Render the cache at the scene resolution multiplied by the scene resolution percentage and this scale, then resample for output. When Follow Viewport Zoom is enabled, render at the viewport resolution multiplied by this scale": (
        "按场景分辨率乘以场景百分比再乘以此比例渲染缓存，并插值缩放后输出。若开启跟随视口缩放，则以视口分辨率为基准乘以此比例来渲染",
        "以場景解析度乘上場景百分比，再乘上此比例算繪快取，並以插值縮放後輸出。若啟用跟隨視窗縮放，則以視窗解析度為基準乘上此比例算繪",
    ),
    "Resolution Percentage": ("分辨率百分比", "解析度百分比"),
    "Cache paused for final render": ("正式渲染中，缓存刷新已暂停", "正式算繪中，已暫停重新整理快取"),
    "Computing compositor cache…": ("正在计算合成器缓存…", "正在計算合成器快取…"),
    "Render with Compositor Caches": ("使用合成器缓存渲染", "使用合成器快取算繪"),
    "Render Image with Caches": ("使用缓存渲染图像", "使用快取算繪影像"),
    "Render Animation with Caches": ("使用缓存渲染动画", "使用快取算繪動畫"),
    "A shared group uses different instance inputs. Make the cache group single-user": (
        "共享节点组的实例使用了不同输入。请为缓存节点组创建单用户副本",
        "共用節點群組的實例使用了不同輸入。請為快取節點群組建立單一使用者副本",
    ),
    "Connect at least one supported upstream compositor output": (
        "请至少连接一个支持的上游合成器输出", "請至少接上一個支援的上游合成器輸出",
    ),
    "Capture requires an editable single-view scene": (
        "捕获需要可编辑的单视图场景", "擷取需要可編輯的單視圖場景",
    ),
    "Resolve the cyclic dependencies between compositor caches": (
        "请解除合成器缓存节点之间的循环依赖", "請解除合成器快取節點之間的循環相依",
    ),
    "The frames exceed the project cache size limit": (
        "这些帧超过工程缓存容量上限", "這些影格超過專案快取容量上限",
    ),
    "The frame exceeds the project cache size limit": (
        "这一帧超过工程缓存容量上限", "這一影格超過專案快取容量上限",
    ),
    "The frame and its upstream caches exceed the project cache size limit": (
        "这一帧及其上游缓存超过工程缓存容量上限", "這一影格與其上游快取超過專案快取容量上限",
    ),
    "Capture did not produce all expected packed cache images": (
        "捕获未生成所有预期的打包图像", "擷取未產生所有預期的封裝影像",
    ),
    "The staged cache no longer matches": ("临时缓存已不匹配", "暫存快取已不相符"),
    "Current: {frame}F · Output: cached {source}F": (
        "当前{frame}F，输出已缓存的{source}F", "目前{frame}F，輸出已快取的{source}F",
    ),
    "Cached frame {frame} may be out of date": (
        "缓存的第 {frame} 帧可能已过时",
        "快取第 {frame} 影格可能已過時",
    ),
    "Cached frame {source} used by an upstream node may be out of date": (
        "上游节点使用的第 {source} 帧可能已过时",
        "上游節點使用的第 {source} 影格可能已過時",
    ),
    "An upstream node has no cached image": (
        "上游节点没有缓存图像",
        "上游節點沒有快取影像",
    ),
    "Add Channel": ("添加通道", "新增通道"),
    "Remove Channel": ("移除通道", "移除通道"),
    "Add a cache input and output pair": (
        "添加一组缓存输入和输出",
        "新增一組快取輸入和輸出",
    ),
    "Remove the last cache channel": (
        "移除最后一个缓存通道",
        "移除最後一個快取通道",
    ),
    "Cached frame {frame}": ("已缓存第 {frame} 帧", "已快取第 {frame} 影格"),
    "Cache is empty": ("缓存为空", "快取為空"),
    "Cache node was not found in the current group": (
        "在当前节点组中找不到缓存节点", "在目前節點群組中找不到快取節點",
    ),
    "Cache refresh failed: {error}": ("缓存刷新失败：{error}", "快取重新整理失敗：{error}"),
    "Use an editable compositor node tree": ("请使用可编辑的合成器节点树", "請使用可編輯的合成器節點樹"),
    "Capture supports color, value and 3D vector passes": (
        "捕获支持颜色、数值和三维向量通道", "擷取支援色彩、數值和三維向量通道",
    ),
    "Capture requires an editable render scene": (
        "捕获需要可编辑的渲染场景", "擷取需要可編輯的算繪場景",
    ),
    "The source view layer does not exist": ("源视图层不存在", "來源視圖層不存在"),
    "Resolve the AOV name conflict on the source view layer": (
        "请解决源视图层上的 AOV 名称冲突", "請解決來源視圖層上的 AOV 名稱衝突",
    ),
    "The capture compositor did not expose the requested passes": (
        "捕获用合成树没有提供所需的通道", "擷取用合成樹未提供所需的通道",
    ),
    "The capture render did not finish": ("捕获渲染未完成", "擷取算繪未完成"),
    "The capture render did not write all requested EXRs": (
        "捕获渲染未写出所有所需的 EXR", "擷取算繪未寫出所有所需的 EXR",
    ),
    "The captured pass did not retain its source resolution": (
        "捕获的通道未能保留源图像尺寸", "擷取的通道未能保留來源影像尺寸",
    ),
    "Blender could not read the captured EXR": ("Blender 无法读取捕获的 EXR", "Blender 無法讀取擷取的 EXR"),
    "The captured EXR has an unexpected floating-point image format": (
        "捕获的 EXR 浮点图像格式不符合预期", "擷取的 EXR 浮點影像格式不符預期",
    ),
    "Blender could not pack the captured EXR": ("Blender 无法打包捕获的 EXR", "Blender 無法封裝擷取的 EXR"),
    "Wait for the current render to finish": ("请等待当前渲染完成", "請等候目前算繪完成"),
}

_GUIDE = (
    (
        "Save the output of compositor nodes and reuse it to avoid repeated renders. You can also freeze part of a shot while editing and previewing the rest.",
        "本插件可以将合成器节点输出的画面保存下来，在后续合成时直接使用，减少重复渲染。你也可以利用它定格部分画面，同时继续编辑和预览其他部分。",
        "本外掛可儲存合成器節點輸出的畫面，供後續合成直接使用，減少重複算繪。也可以定格部分畫面，同時繼續編輯與預覽其他部分。",
    ),
    (
        "Add a node",
        "添加节点：",
        "新增節點：",
    ),
    (
        "In the Compositor, press Shift+A, search for “Compositor Frame Cache” and insert it in a link. Each input has a matching output. Use + and − to change the channel count.",
        "在合成器中按 Shift+A，搜索「合成器帧缓存」，将它插入需要缓存的连线中。每个输入对应一个输出，使用「＋」「－」调整通道数量。",
        "在合成器按 Shift+A，搜尋「合成器影格快取」，將它插入需要快取的連線。每個輸入對應一個輸出，使用「＋」「－」調整通道數量。",
    ),
    (
        "Choose a cache mode",
        "选择缓存模式：",
        "選擇快取模式：",
    ),
    (
        "Bypass — Pass inputs straight through as if the node were absent.",
        "旁路　直接传递输入的内容，相当于没有插入这个节点。",
        "旁路　直接傳遞輸入內容，相當於沒有插入此節點。",
    ),
    (
        "Live — Refresh automatically when you scrub the timeline, play the animation or edit the scene.",
        "实时缓存　拖动时间线、播放动画或修改场景时，自动刷新缓存。",
        "即時快取　拖曳時間軸、播放動畫或修改場景時，自動重新整理快取。",
    ),
    (
        "Manual Cache — Click “Refresh Cache” to capture the current frame. The image stays unchanged as you edit until you refresh again. If the current frame is missing, the nearest cached frame is used.",
        "手动缓存　点击「刷新缓存」保存当前帧的画面。此后即使修改场景，画面也会保持不变，直到你再次刷新缓存。当前帧没有缓存时，会输出时间线上距离当前帧最近的那一帧的缓存。",
        "手動快取　按「重新整理快取」儲存目前影格的畫面。此後即使修改場景，畫面也會保持不變，直到再次重新整理。若目前影格沒有快取，會輸出時間軸上最接近的快取影格。",
    ),
    (
        "Caching and preview",
        "缓存与预览：",
        "快取與預覽：",
    ),
    (
        "Lower “Cache Resolution Scale” for faster previews with less detail.",
        "降低「缓存分辨率比例」可以加快预览速度，但画面细节也会减少。",
        "降低「快取解析度比例」可加快預覽速度，但畫面細節也會減少。",
    ),
    (
        "Enable “Refresh on Mouse Up” to avoid repeated refreshes while scrubbing or adjusting values.",
        "勾选「松开鼠标时刷新」，可以避免拖动时间线或调整参数时频繁刷新缓存。",
        "勾選「放開滑鼠時重新整理」，可避免拖曳時間軸或調整參數時頻繁重新整理快取。",
    ),
    (
        "Enable “Resident Offscreen Renderer” to reduce refresh latency at the cost of ongoing memory and VRAM use.",
        "勾选「常驻离屏实时渲染器」，可以缩短每次刷新缓存时的等待时间，但会持续占用一定的内存和显存。",
        "勾選「常駐離螢幕即時算繪器」，可縮短每次重新整理的等待時間，但會持續占用記憶體及顯示記憶體。",
    ),
    (
        "Click “Cache Project Frame Range” to cache the animation in the background and skip frames that are still valid.",
        "点击「缓存工程帧范围内的帧」，可以在后台缓存整个动画，自动跳过已有且仍然有效的帧。",
        "按「快取專案影格範圍內的影格」，可在背景快取整段動畫，自動略過已有且仍有效的影格。",
    ),
    (
        "Click “Show Cached Frames” to see this node’s cached frames on the Timeline.",
        "点击「显示已缓存帧」，可以在时间线上查看当前节点缓存了哪些帧。",
        "按「顯示已快取影格」，可在時間軸查看目前節點快取了哪些影格。",
    ),
    (
        "Final rendering",
        "正式渲染：",
        "正式算繪：",
    ),
    (
        "In Manual Cache mode, leave “Freeze Frames in Final Render” off to render each frame as it appears in the scene and reuse caches that meet final render requirements. Turn it on to composite with the nearest cached frame. For example, if only frame 20 is cached, the node outputs frame 20 throughout the animation.",
        "在手动缓存模式下，「正式渲染时定格帧」决定正式渲染时是只用有缓存的那几帧，还是每一帧照常渲染：不勾选，按照每一帧实际的场景内容渲染，已有且满足正式渲染要求的缓存会被直接使用；勾选，使用距离当前帧最近的缓存帧进行合成，例如只缓存了第 20 帧，那么整个动画中，这个节点都会输出第 20 帧的画面。",
        "手動快取模式下，未勾選「正式算繪時定格影格」會依各影格的實際場景內容算繪，直接使用符合正式算繪要求的快取。勾選後會使用最接近的快取影格合成，例如只快取第 20 個影格，整段動畫都會輸出第 20 個影格的畫面。",
    ),
    (
        "For animations with multiple scenes or render layers, try “Render Each View Layer Before Compositing the Animation”. This can reduce render time but uses additional temporary disk space.",
        "如果动画需要合成多个场景或渲染层，可以尝试开启「渲染动画时先逐渲染层渲染再合成」。这可能缩短渲染时间，但也需要额外的临时磁盘空间。",
        "若動畫需要合成多個場景或算繪層，可以嘗試開啟「算繪動畫時先逐層算繪再合成」。這可能縮短算繪時間，但需要額外的暫存磁碟空間。",
    ),
    (
        "Saving and cleanup",
        "保存与清理：",
        "儲存與清理：",
    ),
    (
        "Manual caches are saved in the project file. More frames and higher resolutions usually make the file larger. All cache nodes share the budget set above.",
        "手动缓存的画面会随工程文件一起保存。缓存的帧数越多、分辨率越高，工程文件通常也会越大。所有缓存节点共用上方设置的缓存容量上限。",
        "手動快取的畫面會隨專案檔儲存。影格越多、解析度越高，檔案通常也越大。所有快取節點共用上方設定的快取容量上限。",
    ),
    (
        "“Clear Node” clears only the current node. “Clear All” clears every cache node in the project.",
        "「清除本节点」仅清除当前节点的缓存，「清除全部」会清除整个工程中所有缓存节点的缓存。",
        "「清除此節點」僅清除目前節點的快取，「清除全部」會清除整個專案所有快取節點的快取。",
    ),
    (
        "Scripts and AI assistants",
        "脚本与 AI 助手：",
        "指令碼與 AI 助手：",
    ),
    (
        "For Python scripts or AI assistants, see the Python API section of README.md in the add-on’s installation directory. Use get_cache_node_info() to retrieve the current node settings and documentation path.",
        "如需通过 Python 脚本或 AI 助手操作本插件，请参阅插件安装目录下 README.md 中的「Python API」章节。可通过 get_cache_node_info() 获取当前节点的设置及文档路径。",
        "如需透過 Python 指令碼或 AI 助手操作本外掛，請參閱安裝目錄下 README.md 的「Python API」章節。可透過 get_cache_node_info() 取得目前節點設定及文件路徑。",
    ),
)
_CHINESE.update({en: (cn, tw) for en, cn, tw in _GUIDE})


def usage_text():
    return "\n".join(interface_text(en) for en, _, _ in _GUIDE)


TRANSLATIONS = {
    locale: {(CONTEXT, message): translations[index] for message, translations in _CHINESE.items()}
    for index, locale in enumerate(("zh_HANS", "zh_HANT"))
}

# Blender looks up node titles and RNA descriptions in the default tooltip context.
_DEFAULT_TOOLTIPS = (
    "Capture multiple render passes or pass through the live inputs. See the add-on description for details.",
    "Show the first output channel’s current image above the node",
    "Refresh on mouse release after scrubbing or editing cache inputs. Disable to refresh in real time while dragging or editing",
    "When enabled, render the cache using the zoomed viewport bounds and resolution. If camera passepartout opacity is 1, skip the area outside the camera frame. When disabled, use the active camera bounds and scene resolution, then resample to the viewport resolution for display in the viewport",
    "When enabled, composite with the nearest cached frame during final rendering. When disabled, render and composite the current frame, reusing its cache if valid and at final render resolution",
    "Render the cache at the scene resolution multiplied by the scene resolution percentage and this scale, then resample for output. When Follow Viewport Zoom is enabled, render at the viewport resolution multiplied by this scale",
    KEEP_RESOLUTION_TIP,
    "Maximum cache size shared by all cache nodes in this file",
    "Show the selected cache node’s cached frames on the Timeline",
    "Write a bounded plain-text log of cache activity",
    "Keep the real-time renderer running in the background to avoid loading and unloading it. If you save and reopen the project with this option enabled, start it again manually",
    "Render all required frames of each view layer in sequence, then composite frame by frame. This reduces scene and layer switches and reuses render data.\nThis can speed up animations with multiple scenes or view layers, long setup times or mostly static objects.\nIt may slow down single frames, simple scenes, fast renders, scenes with extensive geometry changes, high resolutions, many passes or slow disk I/O.\nIntermediate renders require extra temporary disk space.",
    "Refresh only when you choose to do so",
    "Refresh automatically when scrubbing the timeline, playing the animation or editing the project",
    "Pass each input straight through to its corresponding output",
    "Refresh this node's cache for the current frame",
    "Add a cache input and output pair",
    "Remove the last cache channel",
    "Refresh this node's cache over the project frame range, skipping frames with a valid cache",
    "Stop background caching and keep the frames already cached",
    "Delete all stored frames from this cache node",
    "Delete stored frames from all compositor cache nodes in this project file",
    "Selecting a cache node shows its cached frames on the Timeline. Click to select this node and open a Timeline if needed",
)
for _index, _locale in enumerate(("zh_HANS", "zh_HANT")):
    TRANSLATIONS[_locale].update({("*", message): _CHINESE[message][_index] for message in _DEFAULT_TOOLTIPS})


def interface_text(message):
    return bpy.app.translations.pgettext_iface(message, CONTEXT)


def report_text(message):
    return bpy.app.translations.pgettext_rpt(message, CONTEXT)
