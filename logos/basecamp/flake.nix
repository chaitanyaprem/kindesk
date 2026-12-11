{
  description = "KinDesk Phase 0 and Phase 1 modules for Logos Basecamp";

  inputs = {
    logos-module-builder.url = "github:logos-co/logos-module-builder/9d3b7cc1f5a283d056e21c077bafb49f1b00e24f";
    kindesk-core-src = {
      url = "path:../kindesk_core";
      flake = false;
    };
  };

  outputs = inputs@{ logos-module-builder, kindesk-core-src, ... }:
    let
      lib = logos-module-builder.inputs.nixpkgs.lib;
      core = logos-module-builder.lib.mkLogosModule {
        src = ./kindesk_core;
        configFile = ./kindesk_core/metadata.json;
        flakeInputs = inputs;
        preConfigure = ''
          rm -rf vendor/kindesk_core
          mkdir -p vendor/kindesk_core
          cp -R ${kindesk-core-src}/src/. vendor/kindesk_core/
          test -f vendor/kindesk_core/kindesk_core_module.hpp
          grep -q hostEngine vendor/kindesk_core/kindesk_core_module.hpp
        '';
      };
      backend = logos-module-builder.lib.mkLogosModule {
        src = ./kindesk_ui_backend;
        configFile = ./kindesk_ui_backend/metadata.json;
        flakeInputs = inputs // {
          kindesk_core = core;
        };
      };
      ui = logos-module-builder.lib.mkLogosQmlModule {
        src = ./kindesk_ui;
        configFile = ./kindesk_ui/metadata.json;
        flakeInputs = inputs // {
          kindesk_core = core;
          kindesk_ui_backend = backend;
        };
      };
    in {
      # aarch64-darwin, x86_64-linux, and aarch64-linux match Basecamp 0.4
      # and the systems this POSIX plugin can compile for. The builder also
      # has an x86_64-windows cross target; this plugin is not on it.
      packages = lib.genAttrs [ "aarch64-darwin" "aarch64-linux" "x86_64-linux" ] (system: {
        # Portable slices are the variant Basecamp loads (darwin-arm64,
        # linux-amd64, linux-arm64). The .lgx attr is the -dev variant and
        # the installed Basecamp build does not load it.
        kindesk_core = core.packages.${system}."lgx-portable";
        kindesk_ui_backend = backend.packages.${system}."lgx-portable";
        kindesk_ui = ui.packages.${system}."lgx-portable";
        default = core.packages.${system}."lgx-portable";
      });
    };
}
