import { app } from "../../../scripts/app.js";

const NODE_LIMITS = { TextEncodeQwenImage21GH: 10, MiniMaxH3ImageConditioningGH: 16 };
const imageName = (index) => `image_${String(index + 1).padStart(2, "0")}`;

const isImageInput = (slot) => /^image_\d+$/.test(String(slot?.name || ""));
const connected = (slot) => slot?.link != null;

function imageInputs(node) {
    return (node.inputs || [])
        .map((slot, index) => ({ slot, index }))
        .filter(({ slot }) => isImageInput(slot));
}

function syncImageInputs(node) {
    const maxImages = NODE_LIMITS[node.comfyClass || node.type];
    let inputs = imageInputs(node);

    while (inputs.length > maxImages) {
        const last = inputs[inputs.length - 1];
        node.removeInput(last.index);
        inputs = imageInputs(node);
    }

    if (!inputs.length) {
        node.addInput(imageName(0), "IMAGE");
        inputs = imageInputs(node);
    }

    let lastConnected = -1;
    inputs.forEach(({ slot }, index) => {
        if (connected(slot)) lastConnected = index;
    });
    const targetCount = Math.min(maxImages, Math.max(1, lastConnected + 2));

    while (inputs.length > targetCount) {
        const last = inputs[inputs.length - 1];
        if (connected(last.slot)) break;
        node.removeInput(last.index);
        inputs = imageInputs(node);
    }
    while (inputs.length < targetCount) {
        node.addInput(imageName(inputs.length), "IMAGE");
        inputs = imageInputs(node);
    }

    inputs.forEach(({ slot }, index) => {
        slot.label = `图像 ${index + 1}`;
        slot.type = "IMAGE";
    });
    node.setDirtyCanvas?.(true, true);
}

function labelReferenceSize(node) {
    const slot = (node.inputs || []).find((input) => input?.name === "ref_image_size");
    if (slot) slot.label = "参考图尺寸";
}

function scheduleSync(node) {
    if (node._ghQwen21SyncPending) return;
    node._ghQwen21SyncPending = true;
    requestAnimationFrame(() => {
        node._ghQwen21SyncPending = false;
        syncImageInputs(node);
    });
}

app.registerExtension({
    name: "goohaitools.text_encode_qwen_image_21_gh",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (!NODE_LIMITS[nodeData?.name]) return;

        const originalConfigureNode = nodeType.prototype.configure;
        nodeType.prototype.configure = function (config) {
            if (nodeData.name === "MiniMaxH3ImageConditioningGH" && config?.inputs) {
                config.inputs.forEach((input) => {
                    const match = /^images\.image_(\d+)$/.exec(input.name);
                    if (match) input.name = imageName(Number(match[1]));
                });
            }
            // Core may restore all declared image slots and reorder widget inputs.
            // Keep the saved order before clipboard links reconnect by slot index.
            const inputNames = config?.inputs?.map((input) => input.name);
            const result = originalConfigureNode.apply(this, arguments);
            if (inputNames) {
                const inputs = new Map(this.inputs.map((input) => [input.name, input]));
                this.inputs = [
                    ...inputNames.map((name) => inputs.get(name)).filter(Boolean),
                    ...this.inputs.filter((input) => !inputNames.includes(input.name) && !isImageInput(input)),
                ];
            }
            return result;
        };

        const originalCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            originalCreated?.apply(this, arguments);
            labelReferenceSize(this);
            scheduleSync(this);
        };

        const originalConnections = nodeType.prototype.onConnectionsChange;
        nodeType.prototype.onConnectionsChange = function () {
            originalConnections?.apply(this, arguments);
            labelReferenceSize(this);
            scheduleSync(this);
        };

        const originalConfigure = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function () {
            originalConfigure?.apply(this, arguments);
            labelReferenceSize(this);
            scheduleSync(this);
        };
    },
});
