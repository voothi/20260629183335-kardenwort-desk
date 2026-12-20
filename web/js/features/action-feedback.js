/** Pure title projection; lifecycle and recovery stay in their action owners. */
(function () {
    'use strict';
    function label(action,phase) {
        var outcomes = {failed:'failed',unknown:'needs attention',uncertain:'needs attention',
            partial:'needs attention',saved_view_failed:'view needs refresh',skipped:'skipped',refused:'refused'};
        if (outcomes[phase]) return action + ' ' + outcomes[phase];
        if (['saving','pending','reading','recovering','applying'].indexOf(phase) !== -1) return action + ' pending';
        return '';
    }
    function title(base,primary,states) {
        var stem = String(base).replace(/ - Ready$/,'');
        var labels = Object.keys(states).map(function(action) { return label(action,states[action].phase); }).filter(Boolean);
        if (primary !== base) labels.push(primary.slice(stem.length + 3));
        return labels.length ? stem + ' - ' + labels.join('; ') : base;
    }
    window.ActionFeedback = {title:title,label:label};
})();
