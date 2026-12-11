/* BeamNG AngularJS entry point. Never changes the stock navigation app. */
(function () {
  'use strict';
  var base = (window.__bngHttpBase || '') + '/ui/modules/apps/UniversalMinimap/';
  var loading;
  var driftLoading;
  function loadDrift() {
    if (window.UniversalMinimapDrift) return Promise.resolve(window.UniversalMinimapDrift);
    if (driftLoading) return driftLoading;
    driftLoading = new Promise(function(resolve, reject) {
      var script = document.createElement('script'); script.src = base + 'drift.js';
      script.onload = function(){resolve(window.UniversalMinimapDrift);};
      script.onerror = function(){driftLoading = null; script.remove(); reject(new Error('Drift tools could not load'));};
      document.head.appendChild(script);
    });
    return driftLoading;
  }
  function loadCore() {
    if (window.UniversalMinimap) return Promise.resolve(window.UniversalMinimap);
    if (loading) return loading;
    loading = new Promise(function (resolve, reject) {
      var script = document.createElement('script'); script.src = base + 'core.js';
      script.onload = function () { resolve(window.UniversalMinimap); };
      script.onerror = function () { loading = null; script.remove(); reject(new Error('Minimap renderer failed to load')); };
      document.head.appendChild(script);
    });
    return loading;
  }
  if (!document.getElementById('universal-minimap-style')) {
    var style = document.createElement('link'); style.id = 'universal-minimap-style'; style.rel = 'stylesheet'; style.href = base + 'app.css'; document.head.appendChild(style);
  }
  angular.module('beamng.apps').directive('universalMinimap', [function () {
    return {
      template: '<div class="universal-minimap"><span style="padding:16px">Loading minimap…</span></div>',
      replace: true, restrict: 'EA',
      link: function (scope, element) {
        var view, destroyed = false, heartbeat, lastRequest = 0, lastMapPacket = 0;
        var client = 'umm_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2);
        function lua(command) { if (typeof bngApi !== 'undefined') bngApi.engineLua(command); }
        function publishDrift(model, markers) {
          if (!model.driftAvailable || !/^[0-9.-]+$/.test(model.session || '') || !Number.isSafeInteger(model.revision)) return;
          var entries = markers.slice(0, 500).filter(function(marker) {
            return Array.isArray(marker) && marker.length === 6 && marker.every(Number.isFinite);
          }).map(function(marker) {
            return '{' + marker.map(function(value){return value.toFixed(4);}).join(',') + '}';
          });
          lua('if extensions.universalMinimap then extensions.universalMinimap.setDriftRoute("' + client +
            '","' + model.session + '",' + model.revision + ',{' + entries.join(',') + '}) end');
        }
        function subscribe() { lua('extensions.load("universalMinimap"); if extensions.universalMinimap then extensions.universalMinimap.subscribe("' + client + '") end'); }
        function refresh() {
          var now = Date.now(); if (now - lastRequest < 2000) return; lastRequest = now;
          lua('if extensions.universalMinimap then extensions.universalMinimap.requestMap("' + client + '") end');
        }
        scope.$on('UMinimapMap', function (event, data) {
          if (!view) return;
          view.model.acceptMap(data);
          if (data && typeof data.level === 'string' && typeof data.revision === 'number') lastMapPacket = Date.now();
        });
        scope.$on('UMinimapFrame', function (event, data) {
          if (!view || !data) return;
          view.model.acceptFrame(data, Date.now());
          if (data.level && !view.model.mapReady && !view.model.pending) refresh();
        });
        scope.$on('UMinimapDetails',function(event,data){if(view)view.model.acceptDetails(data);});
        scope.$on('UMinimapZoom',function(event,direction){if(view&&view.zoomInput)view.zoomInput.nativeZoom(direction);});
        scope.$on('$destroy', function () {
          destroyed = true; clearInterval(heartbeat); if (view) view.destroy();
          lua('if extensions.universalMinimap then extensions.universalMinimap.unsubscribe("' + client + '") end');
        });
        loadCore().then(function (core) {
          if (destroyed) return;
          var settings = {};
          try { settings = JSON.parse(localStorage.getItem('universalMinimap.settings.v1') || '{}'); } catch (_) {}
          view = new core.View(element[0], {settings: settings, nativeBindings:true, onRefresh: refresh,
            onRelease: function () { lua('if extensions.universalMinimap then extensions.universalMinimap.setZoomModifier(false) end'); },
            onChange: function (value) {
            try { localStorage.setItem('universalMinimap.settings.v1', JSON.stringify(value)); } catch (_) {}
          }});
          loadDrift().then(function(drift) {
            if (!destroyed && drift) view.drift = new drift.Editor(view, {publish: publishDrift});
          }).catch(function(error) {
            if (!destroyed) console.warn(error.message);
          });
          subscribe();
          heartbeat = setInterval(function () {
            subscribe();
            // Large maps may need many frames to transfer. Do not restart a healthy transfer.
            if ((!view.model.mapReady && Date.now() - lastMapPacket >= 5000) || Date.now() - view.model.lastFrame > 5000) refresh();
          }, 5000);
        }).catch(function (error) { if (!destroyed) element[0].textContent = error.message + '. Reload the UI with Ctrl+F5.'; });
      }
    };
  }]);
}());
