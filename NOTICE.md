# Source and license notices

The sidebar, renderer, path resolver, and their initial tests were extracted from the [`rex` branch of the oh-my-pi fork](https://github.com/HanryYu/oh-my-pi) at `f6e0ad64628d1b939fc036536b5a507106dd0f93`. The fork is based on [oh-my-pi](https://github.com/can1357/oh-my-pi), which descends from [pi-mono](https://github.com/badlogic/pi-mono). The applicable MIT notices are preserved in [LICENSE](LICENSE).

`workspace/lua/unicode.lua` contains width/category ranges derived from the [Unicode 13.0.0 Character Database](https://www.unicode.org/Public/13.0.0/ucd/ReadMe.txt). See [the Unicode data license](LICENSES/Unicode-3.0.txt).

Cargo dependencies are not vendored. Their exact versions are in `workspace/native-panel/Cargo.lock`; each dependency retains its own license. Rex and the coding CLI executables are separate products and are not distributed by this project.
