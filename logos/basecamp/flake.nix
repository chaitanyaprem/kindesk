{
  description = "KinDesk Phase 0-4 modules for Logos Basecamp";

  inputs = {
    logos-module-builder.url = "github:logos-co/logos-module-builder/0.4.0";
    delivery_module_src = {
      url = "github:logos-co/logos-delivery-module/v0.4.2";
      flake = false;
    };
    storage_module_src = {
      url = "github:logos-co/logos-storage-module/v3.1.1";
      flake = false;
    };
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
          test -f vendor/kindesk_core/household_controller.hpp
          test -f vendor/kindesk_core/sync_engine.hpp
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
      packages = lib.genAttrs [ "x86_64-linux" "aarch64-linux" "aarch64-darwin" ] (system: {
        # Portable slices are variant <system> and rewrite Qt/OpenSSL
        # to @rpath / @loader_path. The .lgx attr is <system>-dev and
        # the installed Basecamp build does not load it.
        kindesk_core = core.packages.${system}."lgx-portable";
        kindesk_ui_backend = backend.packages.${system}."lgx-portable";
        kindesk_ui = ui.packages.${system}."lgx-portable";
        default = core.packages.${system}."lgx-portable";
      });
    };
}
