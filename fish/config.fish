set -g fish_greeting ""
set -g fish_key_bindings fish_vi_key_bindings

if status is-interactive
    # Commands to run in interactive sessions can go here
end

alias ls='eza --icons=auto --color=auto'
alias tree='eza --icons=auto --color=auto --tree'
alias fetch='fastfetch'
alias fetchs='fastfetch --logo none'
alias gitl='lazygit'
alias rm='trash'

alias bbdowni='/home/nailfec/Projects/other/BBDown/artifact/BBDown -c "SESSDATA=$BILI_SESSDATA" -info'
alias bbdown='/home/nailfec/Projects/other/BBDown/artifact/BBDown -c "SESSDATA=$BILI_SESSDATA" -e "av1,hevc,avc" --multi-thread false'
alias cxx='clang-repl --Xcc=-std=gnu++23 --Xcc=-include --Xcc=/home/nailfec/Projects/servers/this/cpcppinit.hpp'
alias n-disk="sudo --preserve-env=DISPLAY,WAYLAND_DISPLAY,XDG_RUNTIME_DIR,XAUTHORITY /home/nailfec/.local/bin/disktree /home/nailfec/"
alias n-tts="docker run --gpus all -p 8880:8880 ghcr.io/remsky/kokoro-fastapi-gpu:latest"

test -f ~/.config/fish/secrets.fish; and source ~/.config/fish/secrets.fish

set -gx TERMCMD kitty
set -gx EDITOR nvim
fish_add_path "$HOME/.local/bin"

# inits
fzf --fish | source
zoxide init --cmd cd fish | source

# pnpm
set -gx PNPM_HOME "$HOME/.local/share/pnpm"
fish_add_path "$PNPM_HOME/bin"

# yazi
function yz
    set tmp (mktemp -t "yazi-cwd.XXXXXX")
    command yazi $argv --cwd-file="$tmp"
    if read -z cwd <"$tmp"; and [ "$cwd" != "$PWD" ]; and test -d "$cwd"
        builtin cd -- "$cwd"
    end
    command rm -f -- "$tmp"
end

# fzf
# set -gx FZF_CTRL_T_COMMAND "fd --type f --hidden --follow --exclude .git"
# set -gx FZF_CTRL_T_OPTS "--preview 'bat --color=always --style=numbers --line-range=:500 {}' --preview-window=right:60%"
# set -gx FZF_ALT_C_COMMAND "fd --type d --hidden --follow --exclude .git"
# set -gx FZF_ALT_C_OPTS "--preview 'eza -T --color=always --icons {} | head -200' --preview-window=right:50%"
# set -gx FZF_DEFAULT_OPTS "--height 40% --layout=reverse --border --info=inline"

# bun
set --export BUN_INSTALL "$HOME/.bun"
set --export PATH $BUN_INSTALL/bin $PATH

set -q GHCUP_INSTALL_BASE_PREFIX[1]; or set GHCUP_INSTALL_BASE_PREFIX $HOME
set -gx PATH $HOME/.cabal/bin /home/nailfec/.ghcup/bin $PATH # ghcup-env
set -gx JAVA_HOME /usr/lib/jvm/default
set -gx JDK_JAVA_OPTIONS '-Dawt.useSystemAAFontSettings=on -Dswing.aatext=true -Dswing.defaultlaf=com.sun.java.swing.plaf.gtk.GTKLookAndFeel'
