"""Theme palettes and named theme specifications."""

from copy import deepcopy


DARK = dict(
    name="dark", win="#1c1d20", card="#232428", border="#34353a", text="#f2f2f4", dim="#a3a3a8",
    seg="#2a2b2f", segBorder="#37383d", segOn="#4a4b51", segOnText="#ffffff", segText="#d6d6da",
    input="#232428", inputBorder="#3b3c41", hover="#2d2e33", track="#4a4b50", swOff="#4a4b50",
    checkBg="#5a5b60", navOn="#1e3556", navOnText="#f2f2f4", fill="#2F74D0", blue="#2F7CF6",
    cpu="#ffffff", gpu="#ffffff", mid="#ffffff", grid="#36373c",
    onAccent="#ffffff", knob="#ffffff", handle="#ffffff", handleBorder="rgba(0,0,0,0.18)",
    primaryHover="#ffffff", link="#2F7CF6", onPrimary="#1c1d20",
    primary="#e2e3e8",  # the Apply button: off-white on the dark theme, the accent everywhere else
)
LIGHT = dict(
    name="light", win="#f7f7f8", card="#ffffff", border="#e6e6ea", text="#1d1d1f", dim="#6e6e73",
    seg="#f1f1f4", segBorder="#e3e3e8", segOn="#ffffff", segOnText="#1d1d1f", segText="#2c2c30",
    input="#ffffff", inputBorder="#d9d9de", hover="#f1f1f4", track="#dcdce1", swOff="#d6d6db",
    checkBg="#c4c4c9", navOn="#dce6f8", navOnText="#2F6FD6", fill="#2F74D0", blue="#2F7CF6",
    cpu="#6f7078", gpu="#6f7078", mid="#6f7078", grid="#e6e6ea",
    onAccent="#ffffff", knob="#ffffff", handle="#ffffff", handleBorder="rgba(0,0,0,0.18)",
    primaryHover="#4a8ef8", link="#2F7CF6", onPrimary="#ffffff",
)

GROUPS = ("dark", "light", "color")
THEMES = {
    "nord": {
        "name": "Nord",
        "group": "dark",
        "base": "dark",
        "palette": dict(
            win="#2e3440", card="#3b4252", border="#4c566a", text="#eceff4", dim="#b8c2d4",
            seg="#323a49", segBorder="#4c566a", segOn="#58667e", segOnText="#eceff4", segText="#d8dee9",
            input="#343c4b", inputBorder="#56627a", hover="#465166", track="#55647a", swOff="#55647a",
            checkBg="#88c0d0", navOn="#455b70", navOnText="#eceff4", fill="#81a1c1", blue="#88c0d0",
            cpu="#88c0d0", gpu="#bf616a", mid="#ebcb8b", grid="#4c566a",
            onAccent="#202631", knob="#eceff4", handle="#e5e9f0", primaryHover="#8fbcbb", link="#a3d8e6",
        ),
    },
    "catppuccin": {
        "name": "Catppuccin", "group": "dark", "base": "dark",
        "palette": dict(
            win="#181825", card="#242136", border="#403656", text="#cdd6f4", dim="#a6adc8",
            seg="#302840", segBorder="#4a3e62", segOn="#cba6f7", segOnText="#1e1e2e", segText="#bac2de",
            input="#211d31", inputBorder="#514467", hover="#3b3153", track="#59466c", swOff="#59466c",
            checkBg="#cba6f7", navOn="#49365f", navOnText="#ebd9ff", fill="#cba6f7", blue="#a6e3a1",
            cpu="#89b4fa", gpu="#f38ba8", mid="#f9e2af", grid="#403656",
            onAccent="#1e1e2e", knob="#f5fff4", handle="#f5e8ff", primaryHover="#c1edbd", link="#cba6f7",
        ),
        "shape": {"radius": 0.75},
    },
    "gruvbox": {
        "name": "Gruvbox", "group": "dark", "base": "dark",
        "palette": dict(
            win="#282828", card="#32302f", border="#504945", text="#ebdbb2", dim="#bdae93",
            seg="#3c3836", segBorder="#665c54", segOn="#fabd2f", segOnText="#282828", segText="#d5c4a1",
            input="#32302f", inputBorder="#665c54", hover="#504945", track="#665c54", swOff="#665c54",
            checkBg="#fabd2f", navOn="#50412b", navOnText="#fbdb94", fill="#fabd2f", blue="#fabd2f",
            cpu="#83a598", gpu="#fb4934", mid="#b8bb26", grid="#504945",
            onAccent="#282828", knob="#fff0c9", handle="#ebdbb2", primaryHover="#ffd06a", link="#fabd2f",
        ),
        "shape": {"radius": 0.3},
    },
    "tokyo-night": {
        "name": "Tokyo Night", "group": "dark", "base": "dark",
        "palette": dict(
            win="#1a1b26", card="#202238", border="#343956", text="#c0caf5", dim="#a9b1d6",
            seg="#292e49", segBorder="#3b4163", segOn="#3d518d", segOnText="#f0f2ff", segText="#c0caf5",
            input="#20243a", inputBorder="#41486b", hover="#353b59", track="#4a5075", swOff="#4a5075",
            checkBg="#7aa2f7", navOn="#303e6b", navOnText="#d0ddff", fill="#7aa2f7", blue="#7a9af9",
            cpu="#7dcfff", gpu="#f7768e", mid="#e0af68", grid="#343956",
            onAccent="#151a30", knob="#edf0ff", handle="#c0caf5", primaryHover="#9db7ff", link="#9db7ff",
        ),
        "shape": {"radius": 0.7, "segment_edge": ("", 1, "#5369b1")},
    },
    "breeze": {
        "name": "Breeze", "group": "dark", "base": "dark",
        "palette": dict(
            win="#202428", card="#2a2e32", border="#41474d", text="#eff0f1", dim="#b8bfc6",
            seg="#32373c", segBorder="#484f55", segOn="#247c9f", segOnText="#ffffff", segText="#d5dadf",
            input="#282d31", inputBorder="#485159", hover="#363e44", track="#515c64", swOff="#515c64",
            checkBg="#3daee9", navOn="#194a61", navOnText="#e1f6ff", fill="#3daee9", blue="#3daee9",
            cpu="#3daee9", gpu="#f67487", mid="#fdbc4b", grid="#41474d",
            onAccent="#10262f", knob="#effaff", handle="#eff0f1", primaryHover="#69c6f2", link="#6dc9f5",
        ),
        "shape": {"radius": 0.4},
    },
    "adwaita": {
        "name": "Adwaita", "group": "dark", "base": "dark",
        "palette": dict(
            win="#222222", card="#303030", border="#383838", text="#fafafa", dim="#c0bfc2",
            seg="#3a3a3a", segBorder="#454545", segOn="#1c70d1", segOnText="#ffffff", segText="#e7e7e7",
            input="#373737", inputBorder="#484848", hover="#464646", track="#555555", swOff="#555555",
            checkBg="#78aeed", navOn="#224b7a", navOnText="#e7f2ff", fill="#68a5ef", blue="#78aeed",
            cpu="#78aeed", gpu="#ff7b83", mid="#f8c45c", grid="#464646",
            onAccent="#122541", knob="#ffffff", handle="#f8f8f8", primaryHover="#9bc9ff", link="#8fc5ff",
        ),
        "shape": {"radius": 1.05},
    },
    "oled": {
        "name": "OLED", "group": "dark", "base": "dark",
        "palette": dict(
            win="#000000", card="#080808", border="#333333", text="#f8f8f3", dim="#aaa9a2",
            seg="#0b0b0a", segBorder="#30302c", segOn="#17190c", segOnText="#f8f8ed", segText="#cfcec5",
            input="#090909", inputBorder="#363631", hover="#1b1b16", track="#33342d", swOff="#33342d",
            checkBg="#e2e590", navOn="#282a12", navOnText="#f5f6cc", fill="#c6cf53", blue="#c6cf53",
            cpu="#c6cf53", gpu="#eb8f89", mid="#e9c487", grid="#30302c",
            onAccent="#171a06", knob="#fdfdf5", handle="#ffffff", primaryHover="#e1e979", link="#dce479",
        ),
        "shape": {"radius": 0.75, "segment_edge": ("", 1, "#a2ad3d")},
    },
    "modern-dark": {
        "name": "Modern Dark", "group": "dark", "base": "dark",
        "palette": dict(
            win="#0e1016", card="#151820", border="#383e4e", text="#f1f3fa", dim="#b0b6c6",
            seg="#222633", segBorder="#414858", segOn="#4547d9", segOnText="#ffffff", segText="#d7dceb",
            input="#171b24", inputBorder="#41495b", hover="#292e3f", track="#4b5264", swOff="#414858",
            checkBg="#9292ff", navOn="#2d2c57", navOnText="#dedfff", fill="#7776ff", blue="#9292ff",
            cpu="#8f91ff", gpu="#f6948e", mid="#e9c46e", grid="#383e4e",
            onAccent="#151434", knob="#ffffff", handle="#cbc9ff", primaryHover="#b0acff", link="#a4a5ff",
        ),
        "shape": {"radius": 0.8},
    },
    "mono-luxe": {
        "name": "Mono Luxe", "group": "dark", "base": "dark",
        "palette": dict(
            win="#0c0c0d", card="#151413", border="#756246", text="#f5f0e7", dim="#c6bbac",
            seg="#201d19", segBorder="#65563f", segOn="#e8ddca", segOnText="#241f18", segText="#ded5c9",
            input="#171512", inputBorder="#756246", hover="#2a251e", track="#534b40", swOff="#473e33",
            checkBg="#e8ddca", navOn="#42382b", navOnText="#f2e2c7", fill="#d5b78a", blue="#b79b73",
            cpu="#d5b78a", gpu="#d49794", mid="#b9c4a0", grid="#4b4033",
            onAccent="#241a10", knob="#fff7e8", handle="#f4eadb", primaryHover="#d5b78a", link="#e8c99a",
        ),
        "shape": {"radius": 0.7},
    },
    "carbon": {
        "name": "Carbon", "group": "dark", "base": "dark",
        "palette": dict(
            win="#101112", card="#191b1d", border="#33383c", text="#f4f4f4", dim="#bdbfc1",
            seg="#222427", segBorder="#393c40", segOn="#9e1924", segOnText="#fff7f7", segText="#dcdde0",
            input="#1d2022", inputBorder="#3b4043", hover="#2a2d30", track="#42464a", swOff="#42464a",
            checkBg="#bc2029", navOn="#501a21", navOnText="#ffdcdf", fill="#bc2029", blue="#bc2029",
            cpu="#ff626b", gpu="#e4aaa2", mid="#e4c480", grid="#383c40",
            onAccent="#ffffff", knob="#ffffff", handle="#f2dfdf", primaryHover="#c62630", link="#ff8088",
        ),
        "shape": {"radius": 0.9, "card_edge": ("left", 3, "#b8212c")},
    },
    "graphite-blue": {
        "name": "Graphite Blue", "group": "dark", "base": "dark",
        "palette": dict(
            win="#1b222b", card="#222e3a", border="#3e6079", text="#eff6ff", dim="#b4c8d8",
            seg="#2b3947", segBorder="#45596b", segOn="#549bc6", segOnText="#101f2b", segText="#d7e6f3",
            input="#222c37", inputBorder="#4c6174", hover="#314251", track="#4f6578", swOff="#496072",
            checkBg="#62b8eb", navOn="#31536b", navOnText="#def3ff", fill="#65b6e7", blue="#62b8eb",
            cpu="#65b6e7", gpu="#ef9d94", mid="#e8c57e", grid="#3e566b",
            onAccent="#102230", knob="#f3fbff", handle="#9ed7f8", primaryHover="#8ed2f9", link="#91d5ff",
        ),
    },
    "midnight-emerald": {
        "name": "Midnight Emerald", "group": "dark", "base": "dark",
        "palette": dict(
            win="#05140f", card="#08251c", border="#167052", text="#edfff6", dim="#a3cabb",
            seg="#10362a", segBorder="#1c7057", segOn="#25ea9b", segOnText="#05281a", segText="#cceadd",
            input="#0b2b21", inputBorder="#256b55", hover="#134a38", track="#285a48", swOff="#285a48",
            checkBg="#25ea9b", navOn="#124934", navOnText="#b5f8d9", fill="#24e79a", blue="#22e99b",
            cpu="#29e99d", gpu="#ffa498", mid="#edcf79", grid="#245745",
            onAccent="#05271b", knob="#f1fff8", handle="#e7fff3", primaryHover="#62ffc1", link="#74ffc8",
        ),
    },
    "obsidian-copper": {
        "name": "Obsidian Copper", "group": "dark", "base": "dark",
        "palette": dict(
            win="#120e0c", card="#211915", border="#845a42", text="#fff4ed", dim="#d0b5a5",
            seg="#2c221c", segBorder="#6d503e", segOn="#efa77e", segOnText="#2b190f", segText="#efdbcf",
            input="#221a16", inputBorder="#77533e", hover="#3d2b21", track="#614535", swOff="#563e33",
            checkBg="#efa77e", navOn="#573527", navOnText="#ffdbc6", fill="#ed9364", blue="#ef9b6c",
            cpu="#f0a57d", gpu="#ee8fa5", mid="#e9c566", grid="#593d2e",
            onAccent="#30190f", knob="#fff4e9", handle="#ffd4bd", primaryHover="#ffbd93", link="#ffbf9e",
        ),
    },
    "slate-violet": {
        "name": "Slate Violet", "group": "dark", "base": "dark",
        "palette": dict(
            win="#242738", card="#34384d", border="#4e5370", text="#f6f3ff", dim="#c3c4d9",
            seg="#42475d", segBorder="#575e77", segOn="#bb9df5", segOnText="#2d1c48", segText="#e0e1f2",
            input="#373b50", inputBorder="#5c617c", hover="#454b64", track="#59607b", swOff="#535974",
            checkBg="#c0a1f9", navOn="#51436f", navOnText="#f0e2ff", fill="#bb99f2", blue="#b88ef9",
            cpu="#c6a5ff", gpu="#f8a29b", mid="#e2cc86", grid="#4e5370",
            onAccent="#2d1c48", knob="#ffffff", handle="#f0dcff", primaryHover="#d3b4ff", link="#ddbcff",
        ),
        "shape": {"radius": 1.5},
    },
    "stealth": {
        "name": "Stealth", "group": "dark", "base": "dark",
        "palette": dict(
            win="#151618", card="#222325", border="#36383b", text="#f5f5f6", dim="#bdbec1",
            seg="#28292c", segBorder="#3b3d40", segOn="#333538", segOnText="#ffffff", segText="#dedee0",
            input="#212224", inputBorder="#444548", hover="#303236", track="#45474b", swOff="#4f5154",
            checkBg="#ebebed", navOn="#393b40", navOnText="#ffffff", fill="#eeeeef", blue="#a6a8ac",
            cpu="#c0c3c9", gpu="#e29b97", mid="#e0c99e", grid="#3c3e41",
            onAccent="#191a1c", knob="#ffffff", handle="#fbfbfb", primaryHover="#d3d4d6", link="#e1e3e8",
        ),
        "shape": {"radius": 1.1, "segment_edge": ("bottom", 1, "#d7d8dd")},
    },
    "instrument": {
        "name": "Instrument", "group": "dark", "base": "dark",
        "palette": dict(
            win="#222222", card="#181818", border="#4f4c45", text="#f5eddf", dim="#c6bcac",
            seg="#262626", segBorder="#4a463f", segOn="#624318", segOnText="#ffdc8b", segText="#e4dbcb",
            input="#232323", inputBorder="#544e43", hover="#37322b", track="#555047", swOff="#514c43",
            checkBg="#ffb52e", navOn="#46351e", navOnText="#ffda89", fill="#ffb52e", blue="#ffb52e",
            cpu="#ffba43", gpu="#e98e78", mid="#b9c886", grid="#4c453a",
            onAccent="#291a04", knob="#fff6dc", handle="#fff2cc", primaryHover="#ffc95d", link="#ffca68",
        ),
        "shape": {"radius": 0.7, "caps": True, "segment_edge": ("", 1, "#ba7521")},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:0, "
               "stop:0 #1b1b1b, stop:0.53 #333332, stop:1 #171717)"),
    },
    "terminal": {
        "name": "Terminal", "group": "dark", "base": "dark",
        "palette": dict(
            win="#010501", card="#041008", border="#28753f", text="#74f697", dim="#53c975",
            seg="#06150b", segBorder="#2e9b51", segOn="#35f578", segOnText="#04170a", segText="#70e893",
            input="#06130b", inputBorder="#319653", hover="#102b18", track="#205631", swOff="#205631",
            checkBg="#35f578", navOn="#174922", navOnText="#a0ffb7", fill="#35f578", blue="#35f578",
            cpu="#35f578", gpu="#f08b89", mid="#eeca69", grid="#205631",
            onAccent="#04170a", knob="#04170a", handle="#76ff9f", primaryHover="#7aff9f", link="#8bffae",
        ),
        "shape": {"radius": 0.0, "font": ["JetBrains Mono", "DejaVu Sans Mono", "monospace"]},
    },
    "paper": {
        "name": "Paper",
        "group": "light",
        "base": "light",
        "palette": dict(
            win="#f5efe4", card="#f5efe4", border="#d3c4ae", text="#382b24", dim="#726052",
            seg="#ece2d2", segBorder="#d6c6af", segOn="#fbf7f0", segOnText="#382b24", segText="#514033",
            input="#fbf7f0", inputBorder="#ccbaa1", hover="#e9decc", track="#ddcfbb", swOff="#c8b9a2",
            checkBg="#76513e", navOn="#e6d7c2", navOnText="#644332", fill="#76513e", blue="#80533f",
            cpu="#527180", gpu="#aa563d", mid="#966719", grid="#dfd0ba",
            onAccent="#fff8ed", knob="#fff8ed", handle="#fff8ed", primaryHover="#905f48", link="#7e4935",
        ),
        "shape": {"radius": 0.4, "font": ["Source Serif 4", "DejaVu Serif", "serif"]},
    },
    "arctic": {
        "name": "Arctic", "group": "light", "base": "light",
        "palette": dict(
            win="#e5f3fb", card="#fafcff", border="#b3d4e4", text="#102e42", dim="#4c6678",
            seg="#dceef7", segBorder="#b6d8e7", segOn="#dcf6fb", segOnText="#11374a", segText="#24495e",
            input="#eff8fd", inputBorder="#aecfdf", hover="#dbeef8", track="#c2deeb", swOff="#a9c9d9",
            checkBg="#0080a0", navOn="#c9eef8", navOnText="#10506a", fill="#007b97", blue="#007e9b",
            cpu="#0085a7", gpu="#b65063", mid="#946115", grid="#d2e5ee",
            onAccent="#ffffff", knob="#fbfdff", handle="#fbfdff", primaryHover="#006b86", link="#006986",
            handleBorder="#89b9cd",
        ),
        "shape": {"radius": 0.65, "segment_edge": ("", 1, "#36bcd5")},
    },
    "frost": {
        "name": "Frost", "group": "light", "base": "light",
        "palette": dict(
            win="#d6edf9", card="#e5f5fd", border="#c0dfef", text="#112f4b", dim="#46647c",
            seg="#cee6f4", segBorder="#b6d9ed", segOn="#00b8df", segOnText="#083049", segText="#1d3e5a",
            input="#dff2fd", inputBorder="#aad4eb", hover="#c9e7f7", track="#b7d9eb", swOff="#aacbdd",
            checkBg="#00acd6", navOn="#bce6f8", navOnText="#134363", fill="#00b2dc", blue="#00acd6",
            cpu="#007f9f", gpu="#ae5269", mid="#986719", grid="#c5dfec",
            onAccent="#082c3d", knob="#f7fdff", handle="#f9fdff", primaryHover="#35c6e7", link="#066982",
            handleBorder="#87bbd5",
        ),
        "shape": {"radius": 1.25},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #edf8ff, stop:0.54 #d7edf9, stop:1 #b9dcef)"),
    },
    "coral": {
        "name": "Coral", "group": "light", "base": "light",
        "palette": dict(
            win="#fae9e5", card="#fff6f3", border="#f2d4ce", text="#391f20", dim="#795352",
            seg="#f3e4e1", segBorder="#eed5cf", segOn="#ff7466", segOnText="#431814", segText="#593a39",
            input="#fff5f3", inputBorder="#e8c8c3", hover="#fbe1dc", track="#eed8d3", swOff="#dfbfba",
            checkBg="#f56b5f", navOn="#f8d2c9", navOnText="#752d2b", fill="#fa7465", blue="#f56b5f",
            cpu="#2e729c", gpu="#bc463c", mid="#946422", grid="#ebd8d3",
            onAccent="#401310", knob="#fffaf8", handle="#fffbfa", primaryHover="#ff8a7d", link="#a13830",
            handleBorder="#e9a39c",
        ),
        "shape": {"radius": 1.2},
    },
    "porcelain": {
        "name": "Porcelain", "group": "light", "base": "light",
        "palette": dict(
            win="#f6f8fc", card="#fcfdff", border="#9bb8e0", text="#0c2556", dim="#466189",
            seg="#edf2fa", segBorder="#bdcdec", segOn="#0649bb", segOnText="#ffffff", segText="#213961",
            input="#f9fbff", inputBorder="#abc1e2", hover="#e6eefb", track="#d7e4f6", swOff="#b8c9e2",
            checkBg="#0751ca", navOn="#d9e7fd", navOnText="#123b83", fill="#0751ca", blue="#0751ca",
            cpu="#0751ca", gpu="#b94f57", mid="#906200", grid="#d5e2f3",
            onAccent="#ffffff", knob="#fefeff", handle="#ffffff", primaryHover="#1b63d4", link="#0647aa",
            handleBorder="#6796e0",
        ),
        "shape": {"radius": 0.65},
    },
    "sand": {
        "name": "Sand", "group": "light", "base": "light",
        "palette": dict(
            win="#f4e7d6", card="#fbf4e9", border="#e3cdb4", text="#392517", dim="#725844",
            seg="#efe1d0", segBorder="#e3d0ba", segOn="#ad482b", segOnText="#fffaf1", segText="#4f3829",
            input="#faf1e4", inputBorder="#ddc7ad", hover="#f3e3d0", track="#e7d4be", swOff="#d8bfa6",
            checkBg="#a54529", navOn="#f3d6c2", navOnText="#76351e", fill="#b85130", blue="#a54529",
            cpu="#43768a", gpu="#ae492d", mid="#886223", grid="#e7d7c4",
            onAccent="#fffaf0", knob="#fffaf5", handle="#fffaf5", primaryHover="#9a3f24", link="#963d25",
            handleBorder="#ce9e85",
        ),
        "shape": {"radius": 1.2},
    },
    "mint": {
        "name": "Mint", "group": "light", "base": "light",
        "palette": dict(
            win="#e5f8eb", card="#f3fcf6", border="#c4e7ce", text="#173929", dim="#4b6d58",
            seg="#e1f4e5", segBorder="#c4e6cc", segOn="#1da742", segOnText="#0a2614", segText="#23503a",
            input="#effbf2", inputBorder="#b9dfc2", hover="#dff5e6", track="#c5e8cb", swOff="#accdb4",
            checkBg="#1da742", navOn="#d2f1d8", navOnText="#1b5b32", fill="#1ca63f", blue="#1da742",
            cpu="#25843c", gpu="#b9506e", mid="#906c25", grid="#d9eee0",
            onAccent="#0a2614", knob="#f7fff9", handle="#fafffb", primaryHover="#43c364", link="#1d7133",
            handleBorder="#8dc79e",
        ),
        "shape": {"radius": 1.75},
    },
    "lilac": {
        "name": "Lilac", "group": "light", "base": "light",
        "palette": dict(
            win="#eee4fa", card="#f8f2ff", border="#ded0f1", text="#2d174b", dim="#644e81",
            seg="#eadff8", segBorder="#dac8ee", segOn="#8034ba", segOnText="#fffaff", segText="#492e6b",
            input="#f6effd", inputBorder="#d7c4ed", hover="#ede0fa", track="#ddccef", swOff="#cab7df",
            checkBg="#8034ba", navOn="#e8d4f8", navOnText="#542081", fill="#883bc4", blue="#8034ba",
            cpu="#883bc4", gpu="#b34d72", mid="#8b6418", grid="#e6daf3",
            onAccent="#fffaff", knob="#ffffff", handle="#fffaff", primaryHover="#7029a6", link="#7132a4",
            handleBorder="#c4a5e4",
        ),
        "shape": {"radius": 1.75},
    },
    "newsprint": {
        "name": "Newsprint", "group": "light", "base": "light",
        "palette": dict(
            win="#f5f0e7", card="#f5f0e7", border="#6a6258", text="#1d1b18", dim="#62594c",
            seg="#f4efe6", segBorder="#797166", segOn="#eee2d1", segOnText="#231e18", segText="#322e26",
            input="#f8f4eb", inputBorder="#8d8274", hover="#eae1d3", track="#cec5b7", swOff="#b4a99b",
            checkBg="#25211d", navOn="#eaded0", navOnText="#812d22", fill="#25211d", blue="#25211d",
            cpu="#335865", gpu="#a12e23", mid="#7c622e", grid="#d0c7ba",
            onAccent="#ffffff", knob="#fcfaf4", handle="#fcfaf4", primaryHover="#453b31", link="#a12e23",
            handleBorder="#4d463b",
        ),
        "shape": {"radius": 0.15, "font": ["Noto Serif", "DejaVu Serif", "serif"],
                  "segment_edge": ("", 1, "#7b574a")},
    },
    "sky": {
        "name": "Sky", "group": "light", "base": "light",
        "palette": dict(
            win="#d7effe", card="#eaf7ff", border="#c5e6f8", text="#0f3262", dim="#496987",
            seg="#d8edfc", segBorder="#bbddf5", segOn="#087bc1", segOnText="#ffffff", segText="#244d75",
            input="#e6f5ff", inputBorder="#b2d9f3", hover="#d8efff", track="#bfdff5", swOff="#a7cce6",
            checkBg="#086eb5", navOn="#cbe9fc", navOnText="#0c5087", fill="#2a9fe6", blue="#086eb5",
            cpu="#0875b8", gpu="#bc5473", mid="#94611d", grid="#cce5f7",
            onAccent="#072238", onPrimary="#ffffff", knob="#ffffff", handle="#f6fcff", primaryHover="#238fca", link="#0b66a8",
            handleBorder="#9bc9ee",
        ),
        "shape": {"radius": 1.7},
        "bg": ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
               "stop:0 #edf9ff, stop:1 #bfe3fb)"),
    },
    "snowstorm": {
        "name": "Snowstorm", "group": "light", "base": "light",
        "palette": dict(
            win="#dce6f1", card="#edf2f8", border="#b9c9da", text="#1a283b", dim="#4d6078",
            seg="#d6e0ec", segBorder="#b8c9dc", segOn="#f9fcff", segOnText="#17263a", segText="#2a3c51",
            input="#eaf1f8", inputBorder="#adbed1", hover="#dbe6f1", track="#bbcadd", swOff="#a6b9cf",
            checkBg="#086eb1", navOn="#d2e2f2", navOnText="#174c78", fill="#146ca8", blue="#0875ba",
            cpu="#146ca8", gpu="#aa536c", mid="#98691e", grid="#cedae8",
            onAccent="#ffffff", knob="#ffffff", handle="#f8fcff", primaryHover="#095b93", link="#145d95",
            handleBorder="#96a9c0",
        ),
        "shape": {"radius": 0.95, "segment_edge": ("", 1, "#aebfd3")},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #edf4fa, stop:0.57 #d4e1ee, stop:1 #e8f2fa)"),
    },
    "soft": {
        "name": "Soft", "group": "light", "base": "light",
        "palette": dict(
            win="#e3e8f0", card="#e8edf5", border="#c4cedd", text="#243249", dim="#53627a",
            seg="#dbe3ee", segBorder="#cdd7e5", segOn="#eff4fb", segOnText="#134b9b", segText="#41506a",
            input="#e5ebf4", inputBorder="#c0cbdd", hover="#dbe5f5", track="#c6d1e0", swOff="#b2c0d3",
            checkBg="#145fc3", navOn="#d6e4fa", navOnText="#16478a", fill="#216bd3", blue="#145fc3",
            cpu="#216bd3", gpu="#b34d6a", mid="#966018", grid="#d2dbe7",
            onAccent="#ffffff", knob="#f5f8ff", handle="#f8faff", primaryHover="#0c51ae", link="#1656a9",
            handleBorder="#aebed4",
        ),
        "shape": {"radius": 1.35, "segment_edge": ("", 1, "#bdcde2")},
    },
    "brutalist": {
        "name": "Brutalist", "group": "light", "base": "light",
        "palette": dict(
            win="#ffffff", card="#fdfdfd", border="#171717", text="#101010", dim="#494949",
            seg="#ffffff", segBorder="#151515", segOn="#141414", segOnText="#ffffff", segText="#151515",
            input="#ffffff", inputBorder="#171717", hover="#e9e9e9", track="#aaaaaa", swOff="#d2d2d2",
            checkBg="#151515", navOn="#171717", navOnText="#ffffff", fill="#171717", blue="#ffe500",
            cpu="#1d5da3", gpu="#ad2929", mid="#806600", grid="#b5b5b5",
            onAccent="#ffffff", onPrimary="#101010", knob="#171717", handle="#ffffff", primaryHover="#ffd000", link="#303030",
            handleBorder="#151515",
        ),
        "shape": {"radius": 0.0, "border": 2},
    },
    "silver": {
        "name": "Silver", "group": "light", "base": "light",
        "palette": dict(
            win="#f2f0f2", card="#ffffff", border="#dedbe0", text="#252329", dim="#656268",
            seg="#ebe9ed", segBorder="#e2dfe4", segOn="#ffffff", segOnText="#252329", segText="#3f3c42",
            input="#fdfcfd", inputBorder="#d7d3da", hover="#efedf1", track="#dedbe0", swOff="#c9c6cd",
            checkBg="#0969c5", navOn="#dfedfd", navOnText="#184e91", fill="#0875ce", blue="#0969c5",
            cpu="#0969c5", gpu="#bd5059", mid="#8b661e", grid="#e4e2e7",
            onAccent="#ffffff", knob="#ffffff", handle="#fdfdfd", primaryHover="#085bb1", link="#125da8",
            handleBorder="#c7c4cb",
        ),
        "shape": {"radius": 0.85},
    },
    "mica": {
        "name": "Mica", "group": "light", "base": "light",
        "palette": dict(
            win="#e8edf5", card="#fbfcfe", border="#d4dfed", text="#202d40", dim="#526176",
            seg="#e9edf3", segBorder="#dce4ee", segOn="#f7fbff", segOnText="#133b65", segText="#35465a",
            input="#fbfcff", inputBorder="#cbd7e6", hover="#e5eef8", track="#d1ddec", swOff="#becada",
            checkBg="#0869b1", navOn="#e0edf9", navOnText="#124c80", fill="#0869b1", blue="#0869b1",
            cpu="#0869b1", gpu="#bb4e67", mid="#916315", grid="#d9e2ed",
            onAccent="#ffffff", knob="#ffffff", handle="#f9fcff", primaryHover="#075997", link="#105b98",
            handleBorder="#aabdd1",
        ),
        "shape": {"radius": 0.65, "segment_edge": ("bottom", 1, "#1678bd")},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #eef0f8, stop:1 #dce8f5)"),
    },
    "tonal": {
        "name": "Tonal", "group": "light", "base": "light",
        "palette": dict(
            win="#f3eafb", card="#f9f0ff", border="#efe0f7", text="#32273b", dim="#65586f",
            seg="#ede0f5", segBorder="#ede0f5", segOn="#dfc9fa", segOnText="#302048", segText="#514064",
            input="#efe3f8", inputBorder="#e5d7ef", hover="#e9d9f6", track="#decfed", swOff="#ccbddb",
            checkBg="#6d4aa5", navOn="#e5d4f7", navOnText="#4c3270", fill="#7450ab", blue="#6d4aa5",
            cpu="#7450ab", gpu="#b24e70", mid="#895c27", grid="#e7d9ee",
            onAccent="#ffffff", knob="#ffffff", handle="#fffaff", primaryHover="#5f3b94", link="#674296",
            handleBorder="#d4c4e3",
        ),
        "shape": {"radius": 1.85},
    },
    "rog": {
        "name": "ROG",
        "group": "color",
        "base": "dark",
        "palette": dict(
            win="#151116", card="#1f191f", border="#43313b", text="#f7f0f3", dim="#bfaeb6",
            seg="#261c24", segBorder="#4e3542", segOn="#ff5968", segOnText="#260e14", segText="#e0cfd6",
            input="#231a21", inputBorder="#523642", hover="#36242e", track="#593644", swOff="#513543",
            checkBg="#ff5968", navOn="#542532", navOnText="#ffe0e4", fill="#ff5968", blue="#ff5968",
            cpu="#ff7280", gpu="#fb9781", mid="#f6c471", grid="#43313b",
            onAccent="#260e14", knob="#fff1f3", handle="#ffb1b8", primaryHover="#ff7a86", link="#ff8d97",
        ),
        "shape": {"radius": 0.0, "border": 2, "caps": True},
    },
    "aurora": {
        "name": "Aurora",
        "group": "color",
        "base": "dark",
        "palette": dict(
            win="#10182d", card="#17243a", border="#33435e", text="#ecf4fc", dim="#a8bacf",
            seg="#1e2d46", segBorder="#364763", segOn="#276069", segOnText="#f0fcff", segText="#cad8ea",
            input="#1b2a42", inputBorder="#40536e", hover="#273a56", track="#3b516c", swOff="#3b516c",
            checkBg="#72e1cb", navOn="#34294e", navOnText="#e9daff", fill="#72e1cb", blue="#72e1cb",
            cpu="#72e1cb", gpu="#bf9af8", mid="#f2ca78", grid="#344661",
            onAccent="#112633", knob="#effcfb", handle="#d6f9ff", primaryHover="#9cebd9", link="#c3a6ff",
        ),
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #123c46, stop:0.52 #10182d, stop:1 #382651)"),
    },
    "mesh": {
        "name": "Mesh", "group": "color", "base": "dark",
        "palette": dict(
            win="#040405", card="#111113", border="#2e2e31", text="#f9f8fb", dim="#c4c2c7",
            seg="#222226", segBorder="#323236", segOn="#fafafa", segOnText="#101011", segText="#e5e4e8",
            input="#17171a", inputBorder="#535257", hover="#2c2c30", track="#68686c", swOff="#4b4a4e",
            checkBg="#fafafa", navOn="#363439", navOnText="#ffffff", fill="#f5f5f5", blue="#fafafa",
            cpu="#9bacff", gpu="#ff9888", mid="#e9c57c", grid="#323137",
            onAccent="#101011", knob="#080809", handle="#ffffff", primaryHover="#dedbe4", link="#e8d4ff",
        ),
        "shape": {"radius": 1.3},
        "bg": ("qlineargradient(x1:0, y1:0, x2:0.60, y2:0.74, "
               "stop:0 #192681, stop:0.26 #80136d, stop:0.58 #a33b1d, stop:1 #040405)"),
    },
    "glass": {
        "name": "Glass", "group": "color", "base": "dark",
        "palette": dict(
            win="#313b84", card="#47477f", border="#7775ad", text="#fbfaff", dim="#dddaf1",
            seg="#595792", segBorder="#8783bb", segOn="#e9f3ff", segOnText="#21468d", segText="#f0eaff",
            input="#50508e", inputBorder="#8a86bc", hover="#645897", track="#7776ad", swOff="#7272a6",
            checkBg="#72dbff", navOn="#3a638e", navOnText="#f1fbff", fill="#79d9ff", blue="#58caf9",
            cpu="#7cdcfa", gpu="#ff9fd9", mid="#f9d897", grid="#7676ae",
            onAccent="#142f66", knob="#ffffff", handle="#ffffff", primaryHover="#a3e7ff", link="#d2f4ff",
        ),
        "shape": {"radius": 1.05, "segment_edge": ("", 1, "#aaccff")},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:0.75, "
               "stop:0 #17568f, stop:0.37 #4447a2, stop:0.72 #72468f, stop:1 #9d387b)"),
    },
    "north-wind": {
        "name": "North Wind", "group": "color", "base": "dark",
        "palette": dict(
            win="#1b364a", card="#24465d", border="#4b6e84", text="#eff8fd", dim="#b6d0df",
            seg="#315369", segBorder="#4c7087", segOn="#b6d8ec", segOnText="#143449", segText="#e0eff8",
            input="#29495f", inputBorder="#54768a", hover="#365c72", track="#59798d", swOff="#496b81",
            checkBg="#83def2", navOn="#395e73", navOnText="#e0f6ff", fill="#81ddeb", blue="#69d5ed",
            cpu="#81ddeb", gpu="#ee9c98", mid="#e9c789", grid="#47677c",
            onAccent="#123245", knob="#ffffff", handle="#f4fcff", primaryHover="#a2eafe", link="#a5e9fa",
        ),
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #122b40, stop:0.44 #2b536a, stop:0.73 #1c354b, stop:1 #28495e)"),
    },
    "glacier": {
        "name": "Glacier", "group": "color", "base": "dark",
        "palette": dict(
            win="#073757", card="#0b416b", border="#2c6d95", text="#f1faff", dim="#b8d9ed",
            seg="#144c76", segBorder="#32739d", segOn="#8aeaf8", segOnText="#08334d", segText="#dfedfc",
            input="#0b3d63", inputBorder="#2c6d95", hover="#1a567b", track="#3a7298", swOff="#346583",
            checkBg="#8aeaf8", navOn="#1b6287", navOnText="#e4faff", fill="#8deaf7", blue="#51d8f4",
            cpu="#8deaf7", gpu="#ffaca3", mid="#f8d27e", grid="#306288",
            onAccent="#07304a", knob="#f8feff", handle="#f5fdff", primaryHover="#8deaf7", link="#8deaf7",
        ),
        "shape": {"radius": 0.8},
        "bg": ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
               "stop:0 #073c67, stop:0.62 #082e53, stop:1 #0a4771)"),
    },
    "polar-night": {
        "name": "Polar Night", "group": "color", "base": "dark",
        "palette": dict(
            win="#071625", card="#10263a", border="#304b62", text="#eff7ff", dim="#adbfce",
            seg="#21394d", segBorder="#345168", segOn="#b2cddd", segOnText="#10283b", segText="#d7e5f0",
            input="#122a3d", inputBorder="#38566d", hover="#24435a", track="#426179", swOff="#3c586f",
            checkBg="#84bce1", navOn="#26465f", navOnText="#dcedfa", fill="#80badc", blue="#68b2e2",
            cpu="#8dc8f0", gpu="#ef98a1", mid="#edc484", grid="#344e63",
            onAccent="#10283b", knob="#ffffff", handle="#f3f9ff", primaryHover="#9bd3f3", link="#a2d3f5",
        ),
        "shape": {"radius": 0.75},
        "bg": ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
               "stop:0 #07111e, stop:0.7 #071a2d, stop:1 #103452)"),
    },
    "northern-sea": {
        "name": "Northern Sea", "group": "color", "base": "dark",
        "palette": dict(
            win="#082c37", card="#143b45", border="#3b6570", text="#edfbfc", dim="#b7d3d6",
            seg="#214954", segBorder="#42707b", segOn="#95ddd5", segOnText="#113336", segText="#d8edef",
            input="#163c46", inputBorder="#46727a", hover="#275761", track="#4e7280", swOff="#41636d",
            checkBg="#83e9df", navOn="#2a5960", navOnText="#d4fcf7", fill="#7ce6e1", blue="#58ded6",
            cpu="#86e8dd", gpu="#f39d9e", mid="#f1ce85", grid="#365e67",
            onAccent="#123738", knob="#f4ffff", handle="#edffff", primaryHover="#94f3eb", link="#9bf4ed",
        ),
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #0c4a54, stop:0.44 #092e3a, stop:0.74 #082734, stop:1 #0f5260)"),
    },
    "mountain-dusk": {
        "name": "Mountain Dusk", "group": "color", "base": "dark",
        "palette": dict(
            win="#201b38", card="#2b2844", border="#514764", text="#fff4f4", dim="#d0bed5",
            seg="#3c3856", segBorder="#5d5274", segOn="#fdc4a4", segOnText="#38212b", segText="#e9dae9",
            input="#2b2845", inputBorder="#605676", hover="#423753", track="#625675", swOff="#524863",
            checkBg="#fdab7e", navOn="#543c55", navOnText="#ffe2ce", fill="#f5a36e", blue="#fa9b61",
            cpu="#faa778", gpu="#c5a4ff", mid="#f1d17e", grid="#514764",
            onAccent="#36202c", knob="#fff8f4", handle="#fff7f5", primaryHover="#ffc19b", link="#ffcaac",
        ),
        "bg": ("qlineargradient(x1:0, y1:0, x2:0.29, y2:0.57, "
               "stop:0 #5b2c64, stop:0.21 #a64a42, stop:0.40 #3b2b53, stop:1 #181932)"),
    },
    "pine": {
        "name": "Pine", "group": "color", "base": "dark",
        "palette": dict(
            win="#12271e", card="#1a3429", border="#42604f", text="#eff7eb", dim="#b4c9b5",
            seg="#284639", segBorder="#4c6957", segOn="#cfdfa1", segOnText="#26351e", segText="#dbe9d8",
            input="#203a2c", inputBorder="#496852", hover="#314b37", track="#567058", swOff="#4b6653",
            checkBg="#c9d483", navOn="#3c5435", navOnText="#e9f4cb", fill="#d2df8d", blue="#c9d483",
            cpu="#d2df8d", gpu="#eda490", mid="#e8c679", grid="#405c49",
            onAccent="#23301b", knob="#fffff5", handle="#f5f7df", primaryHover="#e0eaa9", link="#dce8aa",
        ),
        "bg": ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
               "stop:0 #345646, stop:0.35 #142d22, stop:1 #10241b)"),
    },
    "ember": {
        "name": "Ember", "group": "color", "base": "dark",
        "palette": dict(
            win="#231511", card="#32231f", border="#694039", text="#fff3ed", dim="#d2b7ab",
            seg="#452d27", segBorder="#69443b", segOn="#f4ab84", segOnText="#3c2119", segText="#f0d9ce",
            input="#362520", inputBorder="#6d473e", hover="#50342c", track="#704c42", swOff="#61453d",
            checkBg="#fe893c", navOn="#59352a", navOnText="#ffddca", fill="#ff8c3d", blue="#fe893c",
            cpu="#ff9d67", gpu="#f299b0", mid="#efcb73", grid="#573c32",
            onAccent="#351a10", knob="#fff5ee", handle="#fff6ef", primaryHover="#ffae76", link="#ffb488",
        ),
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #29130e, stop:0.46 #211913, stop:0.81 #321b16, stop:1 #71301c)"),
    },
    "tuf": {
        "name": "TUF", "group": "color", "base": "dark",
        "palette": dict(
            win="#1c1e15", card="#26281d", border="#4b4c37", text="#f0ecd8", dim="#c2bda6",
            seg="#303225", segBorder="#565841", segOn="#ffaf0c", segOnText="#27200c", segText="#e4e0c9",
            input="#292b20", inputBorder="#575941", hover="#373a2a", track="#5d5d44", swOff="#52543e",
            checkBg="#ffaf0c", navOn="#514423", navOnText="#ffe7a8", fill="#ffaf0c", blue="#ffaf0c",
            cpu="#ffaf0c", gpu="#ee8b73", mid="#bbc779", grid="#4f513b",
            onAccent="#27200c", knob="#fff9e6", handle="#f9e6b6", primaryHover="#ffc956", link="#ffc459",
        ),
        "shape": {"radius": 0.1},
    },
    "cyberpunk": {
        "name": "Cyberpunk", "group": "color", "base": "dark",
        "palette": dict(
            win="#15091f", card="#241234", border="#944a92", text="#fff0ff", dim="#d1b8de",
            seg="#321a46", segBorder="#73497f", segOn="#b31670", segOnText="#fff5fc", segText="#eed8fc",
            input="#2e173f", inputBorder="#805190", hover="#472450", track="#5e3f72", swOff="#543866",
            checkBg="#52edfc", navOn="#4d2259", navOnText="#ffd6fa", fill="#29e5f2", blue="#28dced",
            cpu="#3cf0ff", gpu="#ff74bd", mid="#f9dc69", grid="#664071",
            onAccent="#12232e", knob="#ffffff", handle="#ebfdff", primaryHover="#86f9ff", link="#66f4ff",
        ),
        "shape": {"radius": 0.9, "card_edge": ("right", 1, "#379db4"),
                  "segment_edge": ("", 1, "#ed53ad")},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #1e0c30, stop:0.56 #230a30, stop:1 #121433)"),
    },
    "hud": {
        "name": "HUD", "group": "color", "base": "dark",
        "palette": dict(
            win="#04171b", card="#092b32", border="#1bbdce", text="#dffcff", dim="#a1cbd0",
            seg="#073842", segBorder="#287a86", segOn="#096479", segOnText="#e2fdff", segText="#c3eef4",
            input="#0c333a", inputBorder="#3b8290", hover="#12515a", track="#326571", swOff="#285762",
            checkBg="#33eaf6", navOn="#134b56", navOnText="#c4fbff", fill="#28e8f4", blue="#29d9eb",
            cpu="#29e7f5", gpu="#ffa28e", mid="#f1d47a", grid="#2d6170",
            onAccent="#062831", knob="#ffffff", handle="#defdff", primaryHover="#75f7ff", link="#7df6fb",
        ),
        "shape": {"radius": 0.35, "border": 2, "segment_edge": ("", 1, "#3dddf2")},
    },
    "rgb-edge": {
        "name": "RGB Edge", "group": "color", "base": "dark",
        "palette": dict(
            win="#101114", card="#191a1f", border="#373940", text="#f8f8fa", dim="#bfc0c8",
            seg="#24262b", segBorder="#3f414a", segOn="#f6f6f8", segOnText="#17181b", segText="#dedfe5",
            input="#202227", inputBorder="#41444b", hover="#30333a", track="#484d56", swOff="#464a53",
            checkBg="#6cabff", navOn="#213e6c", navOnText="#e0edff", fill="#529aff", blue="#6cabff",
            cpu="#67adff", gpu="#ff73cf", mid="#a9e678", grid="#3b424d",
            onAccent="#142338", knob="#ffffff", handle="#ffffff", primaryHover="#8ac1ff", link="#96c8ff",
        ),
        "shape": {"radius": 1.1, "card_edge": ("top", 2, "#e848cf")},
    },
    "racing": {
        "name": "Racing", "group": "color", "base": "dark",
        "palette": dict(
            win="#151410", card="#20201e", border="#927412", text="#fdf8ea", dim="#d1c8ac",
            seg="#2a2822", segBorder="#535044", segOn="#ffca08", segOnText="#241b04", segText="#f1ebd9",
            input="#262521", inputBorder="#5b5441", hover="#393425", track="#564f3b", swOff="#544b33",
            checkBg="#ffca08", navOn="#53451b", navOnText="#ffe990", fill="#ffce10", blue="#ffce10",
            cpu="#ffce10", gpu="#fa8a75", mid="#a9d282", grid="#4e4735",
            onAccent="#241b04", knob="#fffced", handle="#fffced", primaryHover="#ffdf65", link="#ffdf62",
        ),
        "shape": {"radius": 0.3, "card_edge": ("top", 2, "#ffce10")},
    },
    "mecha": {
        "name": "Mecha", "group": "color", "base": "light",
        "palette": dict(
            win="#dedfe0", card="#f0f0f0", border="#a9aeb1", text="#1d242b", dim="#535b63",
            seg="#dce0e3", segBorder="#aeb4b7", segOn="#ff7422", segOnText="#321600", segText="#29343f",
            input="#e7e9eb", inputBorder="#a4abb1", hover="#f5dccb", track="#bdc2c6", swOff="#aab0b5",
            checkBg="#f06a18", navOn="#f9dccb", navOnText="#84380c", fill="#f86b18", blue="#f06a18",
            cpu="#26718d", gpu="#b64516", mid="#846421", grid="#cdd0d2",
            onAccent="#321600", knob="#ffffff", handle="#fffdf9", primaryHover="#ff8a46", link="#9b3d0b",
            handleBorder="#d66320",
        ),
        "shape": {"radius": 0.55, "border": 2, "card_edge": ("left", 3, "#e96a2b")},
    },
    "keycap": {
        "name": "Keycap", "group": "color", "base": "dark",
        "palette": dict(
            win="#171821", card="#252833", border="#444b5e", text="#f1f3fa", dim="#bfc4d3",
            seg="#1d202b", segBorder="#41475c", segOn="#484171", segOnText="#fbf5ff", segText="#dee2ee",
            input="#303342", inputBorder="#565d73", hover="#404458", track="#545b72", swOff="#484f63",
            checkBg="#57c9fa", navOn="#413b63", navOnText="#eedfff", fill="#9176ef", blue="#57c9fa",
            cpu="#57c9fa", gpu="#df8ff5", mid="#f1c481", grid="#465065",
            onAccent="#17182a", knob="#f6fcff", handle="#e0d2ff", primaryHover="#8bdcff", link="#a4dfff",
        ),
        "shape": {"radius": 0.55, "segment_edge": ("bottom", 2, "#9b74fa")},
    },
    "retro-console": {
        "name": "Retro Console", "group": "color", "base": "light",
        "palette": dict(
            win="#d5d0c6", card="#e4dfd5", border="#a8a294", text="#262621", dim="#565148",
            seg="#d6d1c8", segBorder="#a9a395", segOn="#c8301d", segOnText="#ffffff", segText="#333027",
            input="#ddd8cf", inputBorder="#a09b8e", hover="#f0e5d1", track="#b4afa2", swOff="#aaa69a",
            checkBg="#358235", navOn="#f0d482", navOnText="#392915", fill="#205fc7", blue="#205fc7",
            cpu="#205fc7", gpu="#b6382c", mid="#7e5e13", grid="#bdb7a8",
            onAccent="#ffffff", knob="#fffdf9", handle="#fffdf9", primaryHover="#1a4ea5", link="#164fae",
            handleBorder="#2767bc",
        ),
        "shape": {"radius": 1.45, "border": 2},
    },
    "synthwave": {
        "name": "Synthwave", "group": "color", "base": "dark",
        "palette": dict(
            win="#210a38", card="#29113e", border="#962770", text="#fff0fa", dim="#dabbd5",
            seg="#35154a", segBorder="#8a3a86", segOn="#ab246f", segOnText="#fff5f8", segText="#f7ddf4",
            input="#2c1340", inputBorder="#95488c", hover="#492055", track="#6d3375", swOff="#60305f",
            checkBg="#fd77bd", navOn="#5c235d", navOnText="#ffe0f1", fill="#f678af", blue="#fd77bd",
            cpu="#ff9d79", gpu="#f678af", mid="#eed079", grid="#713763",
            onAccent="#391128", knob="#fff9fa", handle="#fff5f9", primaryHover="#ff9ad0", link="#ffacce",
        ),
        "shape": {"radius": 0.8, "segment_edge": ("", 1, "#e554a3")},
        "bg": ("qradialgradient(cx:0.91, cy:0.04, radius:0.95, fx:0.91, fy:0.04, "
               "stop:0 #a54b4a, stop:0.24 #64134f, stop:0.58 #230c43, stop:1 #3a0d52)"),
    },
    "vaporwave": {
        "name": "Vaporwave", "group": "color", "base": "light",
        "palette": dict(
            win="#e7d2fa", card="#ede1fc", border="#b1a5e2", text="#22245e", dim="#584b80",
            seg="#ded9f6", segBorder="#b5abeb", segOn="#f794ec", segOnText="#3b1755", segText="#433268",
            input="#e9e0fa", inputBorder="#aaa4e0", hover="#f4d3f6", track="#d2bee9", swOff="#b9b0d7",
            checkBg="#ed64df", navOn="#edd3fc", navOnText="#642181", fill="#e859db", blue="#00a5e9",
            cpu="#246bb0", gpu="#b425a4", mid="#8d583a", grid="#d1bee9",
            onAccent="#23143f", knob="#ffffff", handle="#f5ffff", primaryHover="#46c4f0", link="#563996",
            handleBorder="#8baace",
        ),
        "shape": {"radius": 0.9, "segment_edge": ("", 1, "#c87cd3")},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #e4c5ff, stop:0.28 #c6f2fc, stop:0.67 #f7caf5, stop:1 #cdc2fa)"),
    },
    "blueprint": {
        "name": "Blueprint", "group": "color", "base": "dark",
        "palette": dict(
            win="#0a316a", card="#0d3a78", border="#8bb6e0", text="#f2f9ff", dim="#bed6ee",
            seg="#104483", segBorder="#9abbdf", segOn="#edf5ff", segOnText="#103570", segText="#e1efff",
            input="#113f79", inputBorder="#87afd8", hover="#24558d", track="#4f75a4", swOff="#395f91",
            checkBg="#f2f9ff", navOn="#2a5e97", navOnText="#f2f9ff", fill="#e8f3ff", blue="#f2f9ff",
            cpu="#e8f3ff", gpu="#ffb1a1", mid="#f7d88a", grid="#4a77a8",
            onAccent="#0d356c", knob="#164784", handle="#123f77", primaryHover="#c7e2ff", link="#cbebff",
            handleBorder="#ffffff",
        ),
        "shape": {"radius": 0.55, "font": ["DejaVu Sans Mono", "Liberation Mono", "monospace"]},
    },
    "chalkboard": {
        "name": "Chalkboard", "group": "color", "base": "dark",
        "palette": dict(
            win="#132d26", card="#19382f", border="#91aca0", text="#f1f5e9", dim="#bdcdc1",
            seg="#1b3d33", segBorder="#a0b7aa", segOn="#e8eee1", segOnText="#1c3b31", segText="#e2ebde",
            input="#19392f", inputBorder="#8ca89c", hover="#2e4d41", track="#608074", swOff="#526e62",
            checkBg="#edf0e3", navOn="#38584a", navOnText="#f6faeb", fill="#e3eadd", blue="#e5eddf",
            cpu="#e6eedf", gpu="#eda9a2", mid="#ebd28b", grid="#59786d",
            onAccent="#1a372d", knob="#234237", handle="#eef1e4", primaryHover="#fbfff1", link="#d1efd8",
        ),
        "shape": {"radius": 0.85, "font": ["Comic Neue", "DejaVu Sans", "sans-serif"]},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #15352b, stop:0.48 #1d3e33, stop:1 #122b25)"),
    },
    "pixel": {
        "name": "Pixel", "group": "color", "base": "dark",
        "palette": dict(
            win="#081333", card="#0b1840", border="#ecce2f", text="#fffdf0", dim="#d8d8c2",
            seg="#142251", segBorder="#d5d6de", segOn="#ffdf05", segOnText="#111631", segText="#f2f3fe",
            input="#101d47", inputBorder="#d5d6de", hover="#233064", track="#53618a", swOff="#435076",
            checkBg="#ffdf05", navOn="#303961", navOnText="#fff3a2", fill="#ffdc08", blue="#ffdc08",
            cpu="#ffdf05", gpu="#ff8cab", mid="#94d7ff", grid="#475477",
            onAccent="#111631", knob="#141c3d", handle="#fffceb", primaryHover="#ffec65", link="#ffe665",
            handleBorder="#131d3c",
        ),
        "shape": {"radius": 0.1, "border": 2, "font": ["DejaVu Sans Mono", "Liberation Mono", "monospace"]},
    },
    "comic": {
        "name": "Comic", "group": "color", "base": "light",
        "palette": dict(
            win="#fff2a3", card="#fffefb", border="#141414", text="#151515", dim="#3e3534",
            seg="#fffdf5", segBorder="#151515", segOn="#ffdf05", segOnText="#17130b", segText="#231e1b",
            input="#fffefb", inputBorder="#171717", hover="#fff1ad", track="#c4b9ae", swOff="#cbbdaa",
            checkBg="#ffdf05", navOn="#ffed84", navOnText="#26190a", fill="#ffdf05", blue="#ffdf05",
            cpu="#1759a2", gpu="#ad2934", mid="#806400", grid="#d4c6b9",
            onAccent="#17130b", knob="#211d16", handle="#ffffff", primaryHover="#f6ba28", link="#8b2030",
            handleBorder="#171717",
        ),
        "shape": {"radius": 0.8, "border": 2, "font": ["Comic Neue", "DejaVu Sans", "sans-serif"]},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:0.33, "
               "stop:0 #fff2a3, stop:0.70 #fff2a3, stop:0.73 #ff7075, stop:1 #ff7075)"),
    },
    "holographic": {
        "name": "Holographic", "group": "color", "base": "dark",
        "palette": dict(
            win="#192239", card="#1e2b43", border="#7998b6", text="#f2f6ff", dim="#c2cde3",
            seg="#283953", segBorder="#718eaf", segOn="#c2dcf8", segOnText="#202b52", segText="#e5eeff",
            input="#25334c", inputBorder="#7897b2", hover="#364968", track="#617b9d", swOff="#4f6889",
            checkBg="#bbccfa", navOn="#3a4a6c", navOnText="#edf1ff", fill="#b3b6fb", blue="#85d8ee",
            cpu="#85d8ee", gpu="#edadef", mid="#f0d79e", grid="#546c8b",
            onAccent="#202949", knob="#f6edff", handle="#def3ff", primaryHover="#b7eafa", link="#c2eaff",
            handleBorder="#aac6f4",
        ),
        "shape": {"radius": 0.85, "segment_edge": ("", 1, "#a8dfeb")},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:1, "
               "stop:0 #29254e, stop:0.24 #385c79, stop:0.62 #222339, stop:1 #634b70)"),
    },
    "clay": {
        "name": "Clay", "group": "color", "base": "light",
        "palette": dict(
            win="#ece1fa", card="#f2e7f9", border="#decbed", text="#282045", dim="#645579",
            seg="#e3d5f1", segBorder="#dbc8ed", segOn="#7b3ec4", segOnText="#fffaff", segText="#443260",
            input="#eadbf5", inputBorder="#d9c4eb", hover="#e3d1f3", track="#d8c3ea", swOff="#c8b3dc",
            checkBg="#7b3ec4", navOn="#e2cef8", navOnText="#58278d", fill="#8950d4", blue="#7b3ec4",
            cpu="#7b3ec4", gpu="#b74f76", mid="#8b6133", grid="#e1d1ee",
            onAccent="#fffaff", knob="#ffffff", handle="#fffaff", primaryHover="#6e30b6", link="#7139a9",
            handleBorder="#c9afe5",
        ),
        "shape": {"radius": 1.65},
        "bg": ("qlineargradient(x1:0, y1:0, x2:1, y2:0.85, "
               "stop:0 #f5dff7, stop:0.6 #ede0ff, stop:1 #dcc5f5)"),
    },
}
THEME_IDS = tuple(THEMES)

# Themes with a painted window background (gui/scenes.py). Their cards let a little of it through.
SCENIC = ("pine", "ember", "mountain-dusk", "north-wind", "glacier", "snowstorm", "polar-night", "northern-sea",
          "aurora", "synthwave", "vaporwave", "blueprint", "hud", "terminal", "cyberpunk", "comic", "holographic",
          "mesh", "glass", "rgb-edge", "racing", "carbon", "chalkboard", "pixel", "rog", "tuf")
for _theme_id in SCENIC:
    THEMES[_theme_id].setdefault("shape", {}).setdefault("card_alpha", 0.8)


def palette_for(theme_id: str) -> dict:
    """Return a fresh palette with the named theme's overrides and style options."""
    spec = THEMES[theme_id]
    base = LIGHT if spec["base"] == "light" else DARK
    palette = {**base, **spec["palette"], "name": theme_id}
    if "onPrimary" not in spec["palette"]:  # text on the primary button follows the accent text unless set
        palette["onPrimary"] = palette["onAccent"]
    if "primary" not in spec["palette"]:  # the primary button is the accent unless a theme names its own
        palette["primary"] = palette["blue"]
    palette["_shape"] = deepcopy(spec.get("shape", {}))
    palette["_bg"] = spec.get("bg", palette["win"])
    return palette
