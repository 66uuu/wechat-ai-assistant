# -*- coding: utf-8 -*-
"""
desktop.py —— 找到"用户真正看到的那个桌面"，并在上面建快捷方式

★ 为什么单独抽一个模块（这个坑踩得很惨）
----------------------------------------
原来的写法是**猜路径**：依次试 `~/Desktop` / `~/OneDrive/Desktop` /
`~/OneDrive/桌面` / `~/桌面`，谁先存在就用谁，最后才查注册表 `Shell Folders`。
看起来挺稳妥，实际藏了一个致命假设：

    **"目录存在" ≠ "它就是当前桌面"**

这台机器就是反例：

    <USER_HOME>    ← 存在，但是**残留的空壳**
    <USER_DATA_DIR>       ← 真正的桌面（桌面目录被重定向到其它盘）

于是 `~/Desktop` 永远先命中，快捷方式全部写进了用户**根本看不到**的目录。
用户连着两轮说"我没看到你放在桌面的快捷方式"，
而我一直回"已创建成功" —— 因为我读回来验证的也是那个错目录，
**自己验证自己，结论永远是对的**。

★ 正确做法：问系统，别猜
------------------------
`SHGetKnownFolderPath(FOLDERID_Desktop)` 是 Windows 的权威接口，
返回的就是资源管理器正在用的那个目录（跟着重定向 / 搬盘走）。
注册表只作兜底，硬编码路径放最后。

★ 怎么验证"我用的这个就是用户看到的那个"
----------------------------------------
用 `Shell.Application` 的 `NameSpace(0)` —— 那是**资源管理器的视角**，
和用户肉眼看到的完全一致。`verify()` 就是干这个的。
建完快捷方式**必须**跑一次 verify，否则又会重演"自己验证自己"。

★ 为什么抽成模块而不是各脚本各写一份
------------------------------------
同一个"找桌面"的逻辑原本在 `_make_shortcuts.py` 和 `_organize_desktop.py`
里各有一份（都是错的）。这个项目的教训是：
**写在注释/文档里的规矩会随时间失效，跑在代码里的公共实现不会。**
"""

import os

HERE = os.path.dirname(os.path.abspath(__file__))

# {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
FOLDERID_Desktop = '{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}'


# ------------------------------------------------------------ 权威路径

def _known_folder():
    """SHGetKnownFolderPath(FOLDERID_Desktop) —— 系统权威答案。

    这是唯一"跟着用户实际设置走"的接口：桌面被 OneDrive 接管、
    被手动挪到别的盘（本机就是 `<USER_DATA_DIR>
    """
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _GUID(ctypes.Structure):
            _fields_ = [('Data1', wt.DWORD), ('Data2', wt.WORD),
                        ('Data3', wt.WORD), ('Data4', ctypes.c_ubyte * 8)]

        parts = FOLDERID_Desktop.strip('{}').split('-')
        g = _GUID()
        g.Data1 = int(parts[0], 16)
        g.Data2 = int(parts[1], 16)
        g.Data3 = int(parts[2], 16)
        for i, b in enumerate(bytes.fromhex(parts[3] + parts[4])):
            g.Data4[i] = b

        ptr = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(g), 0, None, ctypes.byref(ptr))
        path = ptr.value if hr == 0 else None
        try:
            ctypes.windll.ole32.CoTaskMemFree(ptr)
        except Exception:
            pass
        if path and os.path.isdir(path):
            return path
    except Exception:
        pass
    return None


def _registry_desktop():
    """注册表里的桌面路径。User Shell Folders 优先于 Shell Folders。

    ★ 为什么有这个顺序：`Shell Folders` 是**解析后的值**，但它只在登录时
      刷新一次，**可能是过期的** —— 本机它写着 `<USER_HOME>
      而真正生效的是 `User Shell Folders` 里的 `<USER_DATA_DIR>
      当初就是信了 `Shell Folders` 才写错地方。
    """
    try:
        import winreg
        base = (r'Software\Microsoft\Windows\CurrentVersion\Explorer')
        for sub in ('User Shell Folders', 'Shell Folders'):
            try:
                k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, base + '\\' + sub)
                v, _ = winreg.QueryValueEx(k, 'Desktop')
                winreg.CloseKey(k)
                v = os.path.expandvars(v)          # 可能是 %USERPROFILE%\Desktop
                if v and os.path.isdir(v):
                    return v
            except Exception:
                continue
    except Exception:
        pass
    return None


def desktop_dir():
    """用户真正的桌面目录。取不到返回 None。

    顺序：系统权威接口 → 注册表 User Shell Folders → Shell Folders
          → 硬编码候选（最后手段）
    """
    for fn in (_known_folder, _registry_desktop):
        p = fn()
        if p:
            return p
    for p in (os.path.join(os.path.expanduser('~'), 'Desktop'),
              os.path.join(os.path.expanduser('~'), 'OneDrive', 'Desktop'),
              os.path.join(os.path.expanduser('~'), 'OneDrive', '桌面'),
              os.path.join(os.path.expanduser('~'), '桌面')):
        if os.path.isdir(p):
            return p
    return None


# ------------------------------------------------------------ 验证

def explorer_desktop():
    """**资源管理器视角**的桌面目录 —— 也就是用户肉眼看到的那个。

    用 `Shell.Application` 的 `NameSpace(0)`（ssfDESKTOP）。
    取不到返回 None（这时无法验证，按"跳过"处理，别硬判失败）。
    """
    try:
        import win32com.client
        sh = win32com.client.Dispatch('Shell.Application')
        ns = sh.NameSpace(0)
        p = ns.Self.Path
        if p and os.path.isdir(p):
            return p
    except Exception:
        pass
    return None


def verify():
    """交叉验证：我们写入的目录，和资源管理器显示的目录是不是同一个。

    返回 (ok, 说明文本)。ok 为 None 表示**无法判定**（Shell.Application 不可用）。

    ★ 这一步是必须的 —— 不跑它就会重演"自己验证自己"：
      写进错目录 → 再读错目录 → 报告"创建成功" → 用户什么都看不见。
    """
    mine = desktop_dir()
    theirs = explorer_desktop()
    if theirs is None:
        return None, '无法取到资源管理器视角的桌面（跳过交叉验证）'
    if mine is None:
        return False, '取不到桌面目录'
    if os.path.normcase(mine) == os.path.normcase(theirs):
        return True, '一致：%s' % mine
    return False, ('★ 不一致！我写入的是 %s，而资源管理器显示的是 %s'
                   % (mine, theirs))


def desktop_items():
    """资源管理器视角的桌面项名字列表（不含虚拟项的文件系统名）。

    返回 [(显示名, 路径)]；取不到返回 None。
    """
    try:
        import win32com.client
        sh = win32com.client.Dispatch('Shell.Application')
        ns = sh.NameSpace(0)
        out = []
        for it in ns.Items():
            try:
                out.append((it.Name, it.Path))
            except Exception:
                out.append((it.Name, None))
        return out
    except Exception:
        return None


# ------------------------------------------------------------ 建快捷方式

def build_link(path, target, args='', workdir=None, descr='', icon=None,
               window_style=1, hotkey=None):
    """建一个 .lnk。window_style: 1=普通 3=最大化 7=最小化。

    ★ 为什么先删再建：实测**直接覆盖已存在的 .lnk 会报"拒绝访问"**
      （`WshShortcut.Save` → 0x80070005），因为文件被资源管理器占用着。
      但"先删掉、再新建"是可以的 —— 删除只是改目录项，不碰被占用的文件句柄。
    """
    try:
        import win32com.client
    except ImportError:
        return False
    try:
        ws = win32com.client.Dispatch('WScript.Shell')
    except Exception:
        return False

    if os.path.isfile(path):
        try:
            os.remove(path)
        except Exception:
            # 删不掉就换个名字建，别把整件事卡死（并在返回后由调用方报告）
            pass
    try:
        lnk = ws.CreateShortCut(path)
        lnk.TargetPath = target
        lnk.Arguments = args or ''
        if workdir:
            lnk.WorkingDirectory = workdir
        if descr:
            lnk.Description = descr
        lnk.WindowStyle = window_style
        if icon:
            lnk.IconLocation = icon
        if hotkey:
            lnk.Hotkey = hotkey
        lnk.Save()
    except Exception:
        return False
    return os.path.exists(path)


def refresh_explorer():
    """让资源管理器立刻重画桌面（新文件偶尔不会自动出现）。

    `SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None)`。
    失败无所谓 —— 用户按一下 F5 也一样。
    """
    try:
        import ctypes
        SHCNE_ASSOCCHANGED = 0x08000000
        SHCNF_IDLIST = 0x0000
        ctypes.windll.shell32.SHChangeNotify(
            SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None)
        return True
    except Exception:
        return False


if __name__ == '__main__':
    import io
    import sys
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8',
                                  errors='replace', line_buffering=True)
    print()
    print('=' * 62)
    print('  桌面目录自检')
    print('=' * 62)
    print('  SHGetKnownFolderPath : %s' % _known_folder())
    print('  注册表 User Shell F. : %s' % _registry_desktop())
    print('  desktop_dir() 采用   : %s' % desktop_dir())
    print('  资源管理器视角       : %s' % explorer_desktop())
    ok, msg = verify()
    mark = {True: '✓', False: '✗', None: '−'}[ok]
    print('  交叉验证             : %s %s' % (mark, msg))
    print('=' * 62)
    sys.exit(0 if ok else 1)
