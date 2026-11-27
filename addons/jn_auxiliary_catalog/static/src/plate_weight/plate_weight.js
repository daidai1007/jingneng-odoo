import { Component, onWillStart, onWillUpdateProps, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";

const kilograms = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 3, maximumFractionDigits: 6 });
const numericInputs = ["width", "depth", "height", "thickness", "waste_factor"];

class PlateWeight extends Component {
    static template = "jn_auxiliary_catalog.PlateWeight";
    props = useProps(standardWidgetProps);

    setup() {
        this.orm = useService("orm");
        this.state = proxy({ options: null, configuration: {}, specification: "", result: null, busy: false, error: "" });
        this.request = 0;
        onWillStart(() => this.load(this.props.record.resId));
        onWillUpdateProps((props) => {
            if (props.record.resId !== this.recordId) {
                return this.load(props.record.resId);
            }
        });
    }

    async load(id) {
        this.recordId = id;
        this.request += 1;
        Object.assign(this.state, { options: null, specification: "", result: null, busy: false, error: "" });
        if (!id) {
            return;
        }
        try {
            const options = await this.orm.call("product.template", "jn_plate_weight_options", [[id]]);
            if (id === this.recordId) {
                this.state.options = options;
                this.state.configuration = { thickness: 1.5, waste_factor: options.waste_factor };
            }
        } catch (error) {
            if (id === this.recordId) {
                this.state.error = error.data?.message || "无法读取板材重量规则。";
            }
        }
    }

    get ready() {
        const params = this.state.configuration;
        return params.material && params.door && numericInputs.every((name) => Number(params[name]) > 0);
    }

    edit(event) {
        const { name, value } = event.target;
        this.state.configuration[name] = value;
        if (["width", "depth", "height", "material"].includes(name)) {
            this.state.specification = "";
        }
        this.state.result = null;
        this.state.error = "";
    }

    chooseSpecification(event) {
        this.state.specification = event.target.value;
        const row = this.state.options.specifications.find((specification) => String(specification.id) === this.state.specification);
        if (row) {
            const { width, depth, height, material } = row;
            Object.assign(this.state.configuration, {
                width, depth, height, material: this.state.options.materials.includes(material) ? material : "",
            });
        }
        this.state.result = null;
        this.state.error = "";
    }

    async calculate() {
        if (!this.ready || this.state.busy) {
            return;
        }
        const request = ++this.request;
        const params = this.state.configuration;
        const inputs = Object.fromEntries(numericInputs.map((name) => [name, Number(params[name])]));
        inputs.material = params.material;
        inputs.door = params.door;
        Object.assign(this.state, { busy: true, error: "", result: null });
        try {
            const result = await this.orm.call("product.template", "jn_calculate_plate_weight", [[this.recordId], inputs]);
            if (request === this.request) {
                this.state.result = result;
            }
        } catch (error) {
            if (request === this.request) {
                this.state.error = error.data?.message || "重量计算失败，请重试。";
            }
        } finally {
            if (request === this.request) {
                this.state.busy = false;
            }
        }
    }

    formatKg(value) {
        return kilograms.format(value);
    }
}

registry.category("view_widgets").add("jn_plate_weight", { component: PlateWeight });
