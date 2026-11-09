// Enhance the native filters with the site's shared dropdown component.
// Native selects still work when JavaScript is unavailable.
(function () {
    'use strict';
    const controls = [];
    let active = null;
    let navigating = false;
    const forms = Array.from(document.querySelectorAll('[data-statistics-form]'));
    const loading = document.querySelector('[data-statistics-loading]');
    forms.forEach(form => form.addEventListener('submit', event => {
        if (navigating) {
            event.preventDefault();
            return;
        }
        // Switching modes also applies any edits made in the filter controls.
        if (form.classList.contains('statistics-mode-buttons')) {
            const filters = new FormData(document.querySelector('.statistics-filters'));
            form.querySelectorAll('input[type="hidden"]').forEach(input => {
                if (filters.has(input.name)) input.value = filters.get(input.name);
            });
        }
        navigating = true;
        forms.forEach(item => item.setAttribute('aria-busy', 'true'));
        const mode = event.submitter?.value || form.querySelector('[name="mode"]')?.value;
        loading.textContent = mode === 'adjusted'
            ? 'Comparing matches and player progress…' : 'Loading statistics…';
        loading.hidden = false;
    }));

    function close(control, restoreFocus) {
        if (!control) return;
        control.menu.hidden = true;
        control.trigger.setAttribute('aria-expanded', 'false');
        control.root.classList.remove('is-open');
        if (restoreFocus) control.trigger.focus();
        if (active === control) active = null;
    }

    function open(control, last) {
        close(active);
        active = control;
        control.menu.hidden = false;
        control.trigger.setAttribute('aria-expanded', 'true');
        control.root.classList.add('is-open');
        const selected = control.options.find(option => option.dataset.value === control.select.value);
        (last ? control.options[control.options.length - 1] : selected || control.options[0]).focus();
    }

    document.querySelectorAll('[data-statistics-select]').forEach(root => {
        const select = root.querySelector('select');
        const trigger = root.querySelector('[data-filter-trigger]');
        const label = root.querySelector('[data-filter-label]');
        const menu = root.querySelector('[role="listbox"]');
        const options = Array.from(menu.querySelectorAll('[role="option"]'));
        const control = { root, select, trigger, menu, options };
        function sync() {
            label.textContent = select.options[select.selectedIndex].textContent;
            options.forEach(option => {
                const selected = option.dataset.value === select.value;
                option.classList.toggle('is-selected', selected);
                option.setAttribute('aria-selected', String(selected));
            });
        }
        sync();
        select.hidden = true;
        trigger.hidden = false;
        document.getElementById(select.id + '-label').htmlFor = trigger.id;
        select.addEventListener('change', sync);
        trigger.addEventListener('click', () => active === control ? close(control) : open(control));
        trigger.addEventListener('keydown', event => {
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                event.preventDefault();
                open(control, event.key === 'ArrowUp');
            }
        });
        options.forEach(option => option.addEventListener('click', () => {
            select.value = option.dataset.value;
            select.dispatchEvent(new Event('change', { bubbles: true }));
            close(control, true);
        }));
        menu.addEventListener('keydown', event => {
            const index = options.indexOf(document.activeElement);
            let next;
            if (event.key === 'ArrowDown') next = (index + 1) % options.length;
            if (event.key === 'ArrowUp') next = (index - 1 + options.length) % options.length;
            if (event.key === 'Home') next = 0;
            if (event.key === 'End') next = options.length - 1;
            if (next !== undefined) {
                event.preventDefault();
                options[next].focus();
            }
        });
        root.addEventListener('focusout', event => {
            if (!root.contains(event.relatedTarget)) close(control);
        });
        controls.push(control);
    });
    document.addEventListener('click', event => {
        if (active && !active.root.contains(event.target)) close(active);
    });
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && active) {
            event.preventDefault();
            close(active, true);
        }
    });
    // Restore the labels if the browser restores form values on Back/Forward.
    window.addEventListener('pageshow', () => {
        navigating = false;
        forms.forEach(form => form.removeAttribute('aria-busy'));
        if (loading) loading.hidden = true;
        controls.forEach(control => control.select.dispatchEvent(new Event('change')));
    });
})();
